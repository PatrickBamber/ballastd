# Changelog

All notable changes to `ballastd` are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.7.0] - 2026-12-29

**Before you upgrade:**

- The state database moves to schema version 9 at the first start. 0.6.4 and older cannot open it afterwards, so copy `ballastd.db` from
  your `state_dir` first if you may want to go back.
- A lease that names no timer now ends by itself. HTTP and MCP clients that want a standing lease have to pass `"never"`. See **Changed**.
- The new memory guard is on. Under memory pressure it lowers the priority of test runs and compilers that were started without ballastd. It pauses or
  ends none of them unless you allow it. `ballast-guard set unmanaged_action=observe` makes it only watch.

### Added

- **Memory guard for heavy work that nobody declared, and `ballast-guard` to launch it.** `ballast-guard -- pytest -n auto` caps the workers, waits
  while memory is short, and then runs the command, with or without a daemon. The daemon also finds heavy test runs and compilers that were
  started without it. Under memory pressure it lowers their priority and, only if you choose so, pauses or stops them. What it paused or
  lowered is put back, also if the daemon is killed. `ballast-guard status`, `trees` and `log` show what it sees and why it acted; its settings are under
  `[guard]`. See `docs/how-to/guard-heavy-work.md` and `docs/reference/guard.md`. (#74, #78)
- **`ballast headroom`: how many more workers fit now.** Also `GET /headroom` and the MCP tool `get_headroom_recommendation`
  (read scope). It answers with a number of workers, the limiting factor and `scale_up`, `hold` or `scale_down`, from the same
  figures as the admission gates. It is advice only: it reserves nothing and changes nothing. Four new `[advanced]` settings,
  `headroom_*`. CPU load is not an input, and VRAM is not counted. (#67)
- **Pair a phone with a QR code.** **Settings > Pair phone** shows a code that works once and for two minutes. The phone shows a six-digit number, and you
  confirm it in the tray. The code holds no token. The daemon has to listen on an address that the phone reaches. (#72)
- **Tokens without a terminal.** The tray can make a private token file, install the service and start ballastd, and has **Protect ballastd with a
  token** for a daemon that runs without one. It never replaces a token file that is there. (#72)
- **Advanced settings:** `probe_timeout_s` (30 s), `shutdown_timeout_s` (120 s) and `lease_idle_ttl_s` (15 minutes), in `[advanced]`,
  `ballast advanced`, HTTP, MCP and the dashboard. (#66)
- With `--json`, a wrong option or a missing argument is now also reported as JSON (`invalid_argument`, exit code 2). (#61)

### Changed

- **`--wait` and `wait_s` also wait for memory pressure to pass.** Until now the guard (PSI on Linux, `pressure_guard` on macOS)
  refused such a request at once. It now fails with `memory_thrashing` (503) only if the pressure outlasts the wait, or if the guard
  still cannot read its figures then. Without `wait_s` pressure still refuses at once. A guard that hangs is no longer asked again
  until it has answered, and a request without `wait_s` then fails with `memory_thrashing` after 30 seconds instead of never.
  With a guard, `wait_s` is a hard limit: a look at the memory, a verdict or an eviction that ends later admits nobody. Status reads
  no longer hold up the sweeps while the guard hangs. They say after 5 seconds that it cannot be read. (#77)
- **A lease that names no end now has one.** If neither the request nor the profile has `ttl_s` or `idle_ttl_s`, the daemon sets
  `idle_ttl_s` to `lease_idle_ttl_s` plus the longest time that the start may take. So a client that was killed no longer keeps its workload in
  memory for ever. `ballast run` renews by itself. **HTTP and MCP clients that neither renew nor name a timer** have to pass `"never"`
  for a standing lease, or a `ttl_s`. `ballast lease acquire` and **Start** in the dashboard still give a standing lease;
  those of 0.6.4 and before name no timer, so with this daemon their lease has the new end, also over a link. `lease_idle_ttl_s = 0` brings the old behaviour back. (#66)
- The reply to `reserve_memory` and `POST /reservations` has `waited` and `wait_ms`, which include the time of an eviction, and
  `release_reservation` over MCP now answers only with `reservation_id`, `released: true` and `status: "released"`. `attribution_problem` is null if no process or cgroup was named. (#68)
- The dashboard names pools with little room apart from pools whose room is not known, and its texts on read-only pages point at the tray. (#69)
- The README has a quick start and a diagram of how work is admitted. (#79, #80)

### Fixed

- **A drain that timed out could let a start through.** A request still being admitted or launched after `admission_timeout_s` could
  become active once the drain had returned. The drain now fails and ends nothing, that request can only fail, and new work stays refused,
  with `/ready` false, until it is over. (#73)
- **Windows: a restart of ballastd released the memory of a workload that a process had escaped from.** The escape is now stored, and the
  charge stays held until a restart of Windows is proven or you run `ballast state breaches DB --acknowledge WORKLOAD_ID` while ballastd is stopped.
  The state database has schema version 9. It is updated at the first start; an older ballastd then no longer opens it. (#73)
- **Windows: work was admitted while the commit limit could not be read,** although `commit_guard` was on. It is now refused with
  `commit unobserved`. (#73)
- **macOS: a process that left its process group (`setsid`) was neither measured nor stopped,** and its memory counted as released. It is
  now tracked, also over a restart, stopped with the workload, and keeps the charge until it has ended. The macOS section of the reference has the limits. (#73)
- A reservation for a process whose start time could not be read was credited as if it overlapped no workload. It now stays held in full. (#73)
- **A reservation of `ballast mcp` over stdio ends with it,** also if the proxy is killed or its `reserve_memory` still waits. The
  daemon releases what this proxy reserved as soon as its connection closes. After stdin ends, calls under way get 10 seconds. (#68)
- macOS: a reservation can name a background process whose group leader has already ended. (#68)
- **macOS: `POST /reservations` is fast again.** 0.6.4 started 11 system tools for each reservation. The guard now reads its figures
  from the kernel in the daemon itself, fresh for every check, and starts none; a sweep starts `vm_stat` twice. No limit changed. (#65)
- macOS: two readings of the guard at the same time could make it forget how fast the Mac writes to swap, and admit for up to a second. (#65)
- `GET /status` and `POST /plan` could change what the pressure guard told the next admission. They now leave no trace in it. (#71)
- **A store error while a workload was starting could keep the daemon from opening its database again,** or leave a start that nobody could
  end and that held its startup slot. Such starts are now ended and their memory is released once it is proven free. A database that
  is already in that state opens again. (#63)
- A reservation that was cancelled while it waited could, on Python 3.11, go on waiting and take memory. (#59)
- A workload that waited for its startup slot could start on old figures after the memory probe had failed. Now a fresh look has to
  succeed right before the start. (#66)
- A GPU driver call that never returned blocked every admission, release, drain and the end of the daemon. A look at the memory now fails
  after `probe_timeout_s`, and the daemon ends within `shutdown_timeout_s` (at most 10 s later, if a driver call never returns). (#66)
- A reservation or an eviction could rest on old figures if a sweep failed while the memory pressure was checked. The request now fails. (#66)
- `ballast run` and `ballast reserve` refuse an unknown option such as `--priority` on `run`, instead of treating it as the command. (#60)
- `ballastd --version` names `ballastd`. The docs now match what the program does on queue flags, `BALLAST_OWNER_COMMAND`, the macOS guard, and local MCP setup. (#60)

## [0.6.4] - 2026-12-27

### Added

- **`ballast bench` and `ballast tune`.** `bench` times this machine's memory probes and a private daemon with the `fake` driver,
  touches no workload, and keeps the result outside the repository. `tune` proposes a longer `sweep_interval_s` and, on Windows, a larger
  `commit_floor_bytes`, only ever more careful than what is set; safety floors are advice. `--apply` changes the daemon's settings.
  Also `POST /bench`, `/tune/plan`, `/tune/apply` and the MCP tools `run_benchmark`, `plan_tuning`, `apply_tuning`.
- `[advanced]` has `sweep_interval_s`, `bench_*` and `tune_*`. A view of its settings holds numbers and text, and a folder has
  no range (`minimum` and `maximum` are null).
- **Who a reservation is for.** A reservation can name the agent's thread, its run and its job (`identity`), and the program behind it, never its
  arguments. `ballast reserve` and the stdio MCP server find the thread by themselves where the app of the agent
  names it in the environment: `BALLAST_OWNER_THREAD` first, then the variables of the settings (by default that of T3 Code,
  `T3CODE_THREAD_ID`). `--thread`, `--run-id` and `--job-id`, or `identity` over HTTP and MCP, come first.
  It is in `ballast status`, `ballast reservations`, `GET /status`, `GET /reservations`, the MCP tools, the dashboard and the audit log. It is a claim: ballastd shows it, and decides nothing from it.
- **`ballast ownership`**, `GET|POST /ownership`, `[ownership]`, two MCP tools and **Advanced** next to the reservations in the dashboard: which
  variables are read, and whether a reservation has to say who it is for (`required`, off by default).
- **Why a reservation is held in full** (`attribution_problem`), and how many say who they are for and have their memory measured
  (`reservation_coverage`). A cgroup or process that was refused is also in the audit log.
- `pid_start` next to `pid`: a request is refused if that process ID belongs to a later process by now.
- **Windows: admission respects the commit limit** (RAM plus page file). Windows charges every allocation against it, VRAM too, so a
  job could fail with a memory error while gigabytes of RAM were free. Work now starts only if the limit has room as well.
  `GET /status`, `POST /plan`, `ballast status` and MCP show it (`commit`). **A start that was admitted before can now be refused.**
- **Advanced settings:** `commit_guard` (on) and `commit_floor_bytes` (1 GiB) decide whether that limit counts and how much of it stays
  free. Change them with `ballast advanced`, in `[advanced]` in `ballastd.toml`, over `/settings/advanced` or MCP.
- **Who goes first when several requests wait** (`queue_policy`): `first_fit` (as before, the default), `fifo`, `priority`, `shortest`,
  `fair_share` or `deadline`, with `queue_ageing_s` against waiting for ever and `queue_backfill`. They are advanced settings, so `ballast advanced`,
  `[advanced]`, HTTP and MCP change them. See [Order waiting work](docs/QUEUE.md).
- A workload can wait for room too: `wait_s` of `POST /leases` and `acquire_lease`, `--wait` of `ballast run` and `ballast lease acquire`.
- `ballast queue [--fleet]`, `queue` in `GET /status` and `GET /fleet/queue` show who waits, also on linked machines. Placement prefers a machine
  where fewer are ahead.
- **Memory guard in the dashboard.** Live cards for RAM, swap, compressor segments, memory stalls, commit charge and free disk, as far as the
  system has them, with the current pressure (`GET /host/live`).
- **Flight recorder in the dashboard.** A timeline of the recorder log, also from before a reboot: pressure, refused work, throttling, and how the
  run ended (`GET /flight-recorder`). Both routes only read, need a token as every other one does, and do not cross a link. Programs appear by
  name only, never with a path or arguments.
- `ballast init --detect --include-integrated-gpus` also makes a pool for an integrated GPU on Windows.
- **`ballast tray shortcut install|remove|status`** puts ballastd into the Start menu, into `~/Applications` or into the application menu of Linux.
- **A first run without a terminal.** On a computer without a configuration the tray offers **Set up this computer**: after a confirmation it does what
  `ballast init --detect` and `ballast service install --create-tokens` do. The dashboard shows the next steps until there is a first workload.
- **The commit limit in the dashboard:** Settings, Advanced shows how full it is and changes `commit_guard` and `commit_floor_bytes`. Before, only the
  command line, the configuration and MCP could. A test now fails if a setting is missing on one of them.
- CI installs the wheel with its extras on Linux, macOS and Windows, and starts the tray from its shortcut on the last two.
- CI runs the Windows tests on Windows. Before, those that need the real system ran nowhere.
- **macOS: a guard stops new work while the Mac itself is short of memory.** Before, ballastd only showed the pressure. It now looks at
  the pressure level of the kernel, the segments of the memory compressor, swap, swap files, the rate of writing to swap and the free
  space behind it. `ballast status`, `GET /status` (`pressure_guard`) and `ballast doctor` show each figure and its limit.
  **A start that was admitted before can now be refused.** `ballast advanced set macos_guard=off` turns it off.
- **A crash log**: the last memory figures, the largest programs by name and what ballastd decided, in `<state_dir>/telemetry`, at most 16 MiB.
  It holds no arguments, paths, users, owners or addresses. On by default; `ballast advanced set telemetry_log=off`.
- **Caps for programs that ballastd did not start** (macOS, off by default): `heavy_watch` shows them, `heavy_enforce` refuses new work above a cap.
- All limits of the three are settings under **Advanced**: `ballast advanced`, `[advanced]`, `/settings/advanced`, MCP and the dashboard.

### Changed

- `sweep_interval_s` can be changed while the daemon runs. `[daemon] sweep_interval_s` still works, but values over one hour are
  now refused, and so is the key in both `[daemon]` and `[advanced]`.
- macOS: the available memory is now the lowest of three estimates, and `ballast init` proposes a floor of at least 2 GiB (it was 1 GiB on a 16 GiB Mac).
- `ballast status` says which guard is active on each system instead of `psi: guard disabled`.
- The state database has schema version 8. It is updated at the first start; an older ballastd then no longer opens it.
- `ballast mcp config --client codex` also names the variables with the thread, as Codex passes on only those that are named. Print the entry again to get them.
- `GET /status` and MCP `get_status` answer faster on macOS: memory pressure is read with one call of `sysctl` instead of two.
- MCP `tools/list` answers faster: the description of each tool is generated once per server.
- The daemon uses less CPU on Windows with a VRAM pool: of each graphics driver it reads five values from the registry instead of all of them.
- On a Windows PC without an NVIDIA card, each part that needs `nvidia-smi` looks for it once in 30 seconds instead of in every sweep. If you install the driver while
  the daemon runs, it can take that long until it is used. Once `nvidia-smi` has run, it is looked for each time, as before.
- `GET /status` and MCP `get_status` read each workload from the state database once instead of four or five times.
- `ballast` starts faster: the modules that detect the hardware are loaded only by the commands that need them.
- A model server that has just started is read at once, so its use and KV-cache advice appear without waiting for the idle-reading interval.

### Fixed

- A linked machine that still asks this one for figures, but cannot be reached from here, for example because of an access rule of the VPN, is shown as
  "Blocked from here". "Can't be reached" now names those rules too. A loopback address that a machine behind a proxy names for itself next to others is no
  longer tried as a way to it. A link that was already made over such an address keeps it until it is unlinked and paired again.
- The dashboard says how much of the memory promised to workloads is in swap, which is why there may be no room for new work while little is in use.
- The dashboard's table of heavy programs fits a phone with a long program name, and `ballast bench` shows your home folder as `~`, also
  in `folder` of `--json`. `ballast tune --result` takes such a path.
- **Windows: `ballast link` could fail with "Access is denied" and lose the change** when the daemon read `links.json` at that moment, and left a temporary
  file behind. It now waits a moment for the file, says so if that does not help, and tidies up.
- A file that replaced a stale Unix socket is left in place even when it reused that socket's inode and timestamp.
- Windows: a client that reset its connection before it was accepted could end the listener, so nobody reached the daemon, its linked machines or `ballast mcp` over HTTP any more.
- Malformed input found by the new fuzz tests ends in a clear error: very deep JSON or TOML, bytes that are not UTF-8 on the stdio MCP server, lone
  surrogates in an MCP request, `--wait nan`, huge numbers and timeouts, and a daemon URL with spaces or control characters. A URL such as
  `http://[::1]` without a port now reaches that host, and `bcoord` reads large sizes exactly.
- **A tray that could not start from a login entry or a menu said nothing.** It now shows the reason in a dialog. For a login entry that an
  older version made, run `ballast tray autostart enable` again; until then it works as before.
- On Linux, `ballast tray autostart enable` made an entry for a tray that cannot start without PyGObject. It now says what to install, as the tray does.
- A second `ballast tray` for the same daemon showed the same icon twice. It now says that one is running, and ends.
- The dashboard let you save a variable name that can hold a secret under the owners of reservations, and only the daemon refused it.
- **"no other machine can connect here" said neither why nor when it was over.** The log line came every 15 seconds and hid the error number.
  It now names the cause, for example an address that this machine does not have while its VPN is off, comes once per change, and says when it listens again.
  `GET /links` and `ballast status` show the state. Two tries at the same time can no longer leave one behind that fights the listener of the daemon.
- macOS: a swap figure that could not be read counted as 0. New work is now refused until it can be read.
- **An integrated Intel GPU took `gpu0` on Windows laptops,** and the NVIDIA card became `gpu1`. `ballast init` now names NVIDIA cards
  first, in the order of `nvidia-smi`, and makes no pool for an integrated GPU, whose memory is RAM. An existing configuration works as before.
- **Free VRAM on Windows was about 200 MiB too high** for NVIDIA cards: what the driver reserves was missing. It is now never above what
  `nvidia-smi` shows.
- **One process can hold a reservation in each pool it uses,** such as RAM and VRAM. The second was refused with
  `invalid_reservation`. Two in the same pool are still refused.
- Ctrl+Break ends `ballast serve` on Windows with exit code 0 after a clean stop, not 3.
- **The highest use of a KV cache was kept after the launch options had changed,** such as the context length, so Optimise could
  suggest a size from another configuration. The figures now belong to the configuration they were read under. Those kept
  before are dropped.

## [0.6.3] - 2026-12-26

### Added

- **Optional job coordination (#28, #34).** On Linux and macOS, `bcoord` lets batch jobs give way to
  interactive work and queues benchmarks so they run one at a time. With a running daemon, jobs
  that declare memory use `ballast reserve --no-evict`. Batch jobs on Apple Silicon now use
  utility QoS by default. See the [separate installation instructions](packages/coord/README.md).

- CI also runs the test suite on macOS (Apple Silicon, Python 3.12 and 3.14). Before, it tested the macOS code only on Linux.
- `scripts/mac_smoke.sh` installs ballastd into a temporary directory on a Mac and checks it end to end.
- **Advanced settings of Auto Optimise:** below which share of free memory it acts, how long the memory has to stay low, the pause between
  stops, how many stops in a row, how long a plan stays valid, and how long to wait for a server. The defaults are the figures that were fixed before.
  Change them in the dashboard under **Advanced**, with `ballast auto`, in `[auto_optimise]` in `ballastd.toml`, or over MCP.
- `ballast auto mode` turns Auto Optimise on and off from the command line.
- **A reservation can wait for room (#36):** `ballast reserve --wait S`, or `wait_s` over HTTP and MCP, up to 60 seconds. Before, a caller that saw enough
  room in `GET /status` could still be refused because another one was faster. A refusal now has details: what
  would fit (`admissible_bytes`) and when to ask again (`retry_after_s`).
- **Swap and memory pressure on macOS (#36)** in `GET /status`, `ballast status`, MCP `get_status` and the dashboard. They are only shown.

### Fixed

- **macOS counted the memory of `ballast reserve` twice (#36):** the reservation stayed held in full on top of what the command used, so about half as
  many jobs ran at once. It is now attributed to the command's process and everything that starts, and all reservations are
  credited, not only the largest. Pages that forked processes share, and pages of mapped files, still stay held. `--pid` on macOS now includes descendants. On Linux
  without a systemd user manager the command's own process is measured.
- **Higher-priority workloads are protected (#35).** Previously, priority only sorted the victims. Now a workload
  stops only those of the same or a lower priority, and a reservation only those of priority 0 or lower. If that
  does not make enough room, the request fails with `insufficient_memory`, and the message and the plan
  name the workloads that were left alone. This is also
  the answer, instead of `recently_evicted`, to an evicted workload that asks again while only higher priorities
  are in its way. **A request that stopped a higher priority before is now refused.**
- **Local MCP setup (#33).** `ballast mcp config` printed an entry with `--url http://127.0.0.1:7433`, whatever port the daemon has, and
  an address that is given never gets the local token: a daemon with tokens answered 401. The entry for the daemon of this machine now has
  no address, so `ballast mcp` finds it and its token file. **Print an existing entry again, or remove `--url` from it.**
- An MCP client that passes on `${BALLASTD_TOKEN}` as it is, instead of its value, no longer sends that text as the token.

## [0.6.2] - 2026-12-25

The first release on PyPI. The program is the same as 0.6.1.

### Added

- **Install from PyPI:** `uv tool install "ballastd[links]"` or `pipx install "ballastd[links]"`. An installation from the
  repository stays with that source, and one pinned to a tag never updates. To change to PyPI, run
  `uv tool install --force "ballastd[links]"` or `pipx install --force "ballastd[links]"`, with the extras you use.
- A workflow that uploads an approved release to PyPI, without any stored token. [RELEASING.md](RELEASING.md) has the steps.

## [0.6.1] - 2026-12-25

An evicted workload says why and for whom, and two agents no longer stop each other's model in turn. Swap and memory
pressure are shown, ballastd contacts nobody outside, and there is a public benchmark log.

### Added

- **Swap and memory pressure are shown** in the pool's panel, `GET /status` and `ballast status`: swap in use, how fast it
  moves, and how close pressure is to the point where new starts stop. The dashboard warns before that.
- **`ballast lease acquire` and `ballast run` warn like `ballast plan`** if vLLM may find too little free memory. All of them
  now also do so for a vLLM command without `--gpu-memory-utilization`, with vLLM's default of 92%.
- **Short peaks of a busy vLLM server are seen.** While it has requests, its memory and KV cache are read every 250 ms
  (Linux with an NVIDIA GPU). Admission still uses full sweeps only.
- **An evicted workload says why.** Its lease answers `lease_evicted` with a reason and a time to wait, not `unknown_lease`.
  `GET /status`, `ballast status` and the MCP tools say the same, and `ballast run` ends its command with exit code 7. All of them name the workload or reservation it was stopped for,
  or the operator (`evicted_for`).
- **A cooldown after an eviction** (`eviction_cooldown_s`, 60 s): until then a workload starts only if it fits without
  evicting another, so two agents no longer stop each other's model in turn. It counts from the end of the stop and doubles
  with each eviction in a row. Instances of a profile that stop together count as one eviction. The dashboard still
  offers to reuse a running instance of a profile with a `placement_group`.
- **A benchmark log** in `docs/benchmarks/`: method, rules written down beforehand, and a summary per run. The harness is in
  `scripts/benchmark/`. Raw data is kept privately, and `scripts/check_benchmarks.py` fails if any gets into the repository.

### Changed

- The usage shown for a workload includes what it has in swap. Its room stays held, as before.
- The daemon calls the NVIDIA library itself and keeps it open, instead of starting `nvidia-smi` four times per sweep. That
  was most of its CPU time.
- ballastd learns its own addresses from the system's list of interfaces. Before, it opened a UDP socket towards two outside
  addresses every few seconds. Nothing was sent, but it looked as if something could be. It starts no program for this.
- `ballast run` renews its lease at least every 10 seconds, so it learns of an eviction that soon whatever the idle TTL is.
- The telemetry export built into FastAPI is switched off in the code. It was off by default, but the environment could turn it on.

### Fixed

- `GET /profiles` and the dashboard no longer show the path of a home folder, which holds a user's name, but `~`. This
  includes Windows names with spaces. The path of a web address stays as it is.
- Renewing a lease that is over is answered only to its owner, as a release is, and not while the daemon's state is
  inconsistent.
- `--json` errors of the CLI include `details`, for example why a lease was evicted and how long to wait.
- Workloads started at the same moment no longer fail each other with `probe_error`.
- A stop no longer waits up to half a minute for the kernel to write the last lines of a log. Up to 1 MiB of file pages that
  are not on disk yet does not block a verified release.

## [0.6.0] - 2026-12-24

Memory that manages itself if you let it, advice from what vLLM really uses, and a demo with three machines. It includes
0.5.3. The first public release: [release notes](docs/release-notes/v0.6.0.md). The versions below it were steps on the
way, and are kept here as history only.

### Added

- **Auto Optimise.** Off, Balanced or Aggressive in the dashboard: when room for new work stays low, the daemon stops one idle
  workload at a time, after checking again that nobody uses it. Off after each restart. `POST /optimise/auto`.
- **Reservations find their Docker container.** `ballast reserve … -- docker run …`, also from inside a script, measures the
  container, so its memory no longer counts twice. `--docker-container NAME` for launches it cannot see.
- **A click on any part of the memory opens its details**: workloads, reservations, the system, promises, the floor and the cache.
- **A KV cache that is too big is named.** After a day of readings, Optimise suggests a smaller `--kv-cache-memory-bytes` from
  the highest use seen and from what vLLM says one full conversation takes.
- **A warning before a vLLM start that will probably fail**, as vLLM wants its `--gpu-memory-utilization` to be free. A start
  that did fail names it as a likely cause.
- **The output of a container that failed to start is kept** in `failed-starts/<profile>.log` of the state directory. It was
  deleted with the container.
- Each card shows the highest sampled use, what is still held, and the share of memory that vLLM is told to expect.
- **`ballast demo` shows three linked machines**, all made up, with the memory details, the vLLM start warning and the advice
  on the KV cache. The two linked ones need the extra `ballastd[links]`.

### Fixed

- `ballast link share-back` sent the host name even if `[daemon] display_name` is set. Sharing back again now also updates the
  name on the other machine, unless somebody chose that name there.
- The size of the KV cache is shown as a setting. It was drawn as if it had been measured.
- "System" is now "System and unattributed usage", as it can hold programs that ballastd was not told about.
- A model that is still loading no longer shows a connection error as if it had failed.

### Known limits

- The advice on the KV cache comes from samples. A smaller cache holds fewer long conversations at once: vLLM makes the others
  wait. It needs a day of readings, one engine, and a cache set with `--kv-cache-memory-bytes`.
- Hybrid models need a block of the cache for each of `--max-num-seqs` (256 unless set), so a small cache may need a lower
  limit, such as 32. Requests above it wait.
- `ballast reserve … -- SCRIPT` measures the first container that the script starts. If that is only a helper, name the right
  one with `--docker-container`.
- The start warning is only a warning, as not every version of vLLM checks its free memory.

## [0.5.3] - not released

Every linked machine can see all the others, memory figures that explain themselves, and suggestions you can act on.
Its changes are part of 0.6.0.

### Added

- **Two-way links.** "Let that machine see this one too" when you pair, or later with one confirmation. Nobody has to
  pair by hand twice. Either side can end both directions.
- **Connect the whole fleet.** A machine linked with two others can introduce them to each other. Nothing is trusted before somebody
  approves it on each of the two. See [the decision](docs/decisions/0010-two-way-links.md).
- **A map of all machines** with the direction of each link, how it is reached (Tailscale, local network, direct), what is in
  use, on standby, reconnecting or offline, a list as the other view, and a search.
- **Several addresses per link.** If the one in use stops answering, the next one is tried. A change is never sent twice.
- **Preferences per machine**: prefer, less often, or manual only. They order the recommendations.
- **Suggested actions** for all machines: move a workload to where there is room, free idle memory, correct a declared
  size, repair a link. Each one asks before anything happens. `GET /fleet/suggestions`.
- **Optimise explains itself.** Beyond idle workloads it names sizes that are far above or below the measured use,
  what makes a pool short, and why each of the others stays.
- **How long a start takes**: elapsed time, and the usual time of the last starts of that profile.
- `ballast link share-back`, `unlink`, `introduce`, `proposals` and `accept`.
- Forms for bug reports and feature requests, linked in the About panel.

### Changed

- The dashboard shows what is **free now** and the **room for new work** apart from each other, in one bar over all of the
  memory: KV cache, model, services, the system, what is promised, the safety floor and the file cache.
- "Who uses what" names the dashboard, the command line and known apps instead of raw owner ids.
- A click anywhere on a machine opens it.
- A pool that is short only because a model is loading says "Loading, settling", not "Overcommitted".

### Fixed

- **Headroom while a model loads.** A starting workload owed its full size although part of it was loaded and already
  missing from the available memory, so that part counted twice and headroom could fall far below zero.
- File cache in use (`active_file`) counted as used by the workload and as available at the same time.
- A `memory.stat` that cannot be read makes the use of a workload unknown, so its charge stays held. It counted as all
  of `memory.current`, which could show more room than there was.
- A machine that connected at the moment the link listener closed could be left waiting without an answer.
- A short failure to read the NVIDIA figures is tried again once, and is shown if it stays.
- Pairing again failed while the old approval was still there, and only one of two machines with the same name could
  connect.

## [0.5.2] - not released

Several machines in one dashboard, a daemon that comes back by itself, and sign-in from the tray. It includes
everything since 0.4.0.

### Added

- **Machines in the dashboard** (Settings): add a machine, share this one, compare keys, approve, limit, revoke
  and pair again, with a table of all links and their state. The tray and the dashboard of a machine both tell when
  a dashboard asks for access.
- **Why a machine is offline**, in words and with what to do: ballastd is not running, the machine cannot be
  reached, its approval is missing or was revoked, or its identity changed.
- **The daemon comes back by itself.** `ballast service` now works on Windows (a scheduled task without a window),
  and restarts the daemon whenever it ends, on every system. New: `ballast service start` and `stop`.
- The tray shows when the daemon of its own computer is down, and offers **Start**.
- **Open dashboard signs the browser in** if the daemon uses tokens: the page and the tray show the same six
  digits, and you confirm. No token is in the address, a log or the clipboard. The menu names the computer that it
  opens.
- **An introduction** for a new browser: five short pictures of the memory budget, workloads and reservations,
  Optimise, linked machines with recommendations, and tokens. Skip it, or open it again in Settings.
- `ballast service install --create-tokens` makes the token file with two random tokens and never shows them.
- [docs/REFERENCE.md](docs/REFERENCE.md) has what the README no longer goes into.
- **Linked machines** (`ballast link`, optional extra `ballastd[links]`): one dashboard with an overview of
  all machines and a tab for each. Pairing takes a single-use invitation and a fingerprint compared on both
  sides; each link has a key of its own, only looks unless the target approves control, and can be revoked at
  any time. See [Several machines](README.md#several-machines).
- **Where should it run?** Profiles with the same `placement_group` are compared across linked machines before
  a start. The dashboard recommends one; nothing starts until you confirm, and only the chosen machine's own
  daemon admits it.

### Changed

- Links work without a setting. They are kept in `links` next to the configuration; `[api] links = false` switches
  them off, and `links_dir` still moves them. Nothing listens before you share a machine.
- The sign-in page says which computer it belongs to, and where that one keeps its tokens.
- An installed service gets the restarts once you run `ballast service install` again.
- The dashboard shows current access and lets a read-only user unlock full control
  in Settings without clearing a working token first.
- The dashboard and tray show the daemon's hostname or configured `[daemon]`
  `display_name` and total pool capacity.
- Optimise explains how many workloads stayed and when to check metrics.
- ballastd is under the Apache License 2.0. The wheel and the source archive contain `LICENSE` and `NOTICE`.

### Fixed

- Windows: `serve --env-file` works, and the client and tray read the tokens of the local daemon from
  `ballastd.env`, if only your user, `SYSTEM` and the administrators can open that file.
- macOS: `ballast service install` over a running service waits until launchd has let the old one go. It could
  fail and leave the daemon stopped.
- Windows: links are refused if other accounts can open `links_dir` or a key in it.
- Windows: `ballast link connect` no longer waits for a prompt when its input is `NUL`.

## [0.4.0] - 2026-12-23

A tray icon, a new dashboard with the details of each workload, and `ballast optimise`, which frees
the memory of idle workloads after you agree.

### Added

- **Tray icon** (`ballast tray`), an optional extra: `ballastd[tray]`. Green is healthy (on macOS white or
  black, like the icons around it), amber
  means that a pool has less than 10% headroom, red that the daemon is down, not ready or
  refuses the token. The menu shows each pool's headroom, the workloads, the leases and the
  largest model loaded, and offers stop, evict and drain, each after a confirmation, and the
  dashboard (`/ui`). It is a client of the existing HTTP API with the endpoint and tokens
  that `ballast` uses, and listens on nothing. The daemon and its dependencies are unchanged.
  See [docs/SETUP.md](docs/SETUP.md#5-add-a-tray-icon) and the
  [decision record](docs/decisions/0001-tray-stack.md).
- `ballast tray autostart enable|disable|status` starts it at login: an XDG autostart entry on
  Linux, a LaunchAgent on macOS, the user's `Run` registry key on Windows. None of them
  contains an address or a token. `status` warns if the program it starts is gone.
- `ballast demo` runs a made-up machine to show or record the tray and the web GUI: invented
  workloads in two pools, no programs, no tokens, and nothing in common with the real daemon.
  [docs/DEMO.md](docs/DEMO.md) is the script.

- **Dashboard** (`/ui`): a new design. A strip on top has the headroom of all pools, what is loaded,
  the health and the tokens per second. Each pool shows what is free, with its recent course; a
  card per workload its state, share of memory and controls; a graph who holds what, takes it from
  where and depends on what. Changes are animated, unless the system asks for reduced
  motion. Buttons say what they do, and a panel has the version, links and settings. Still no
  build step and no library.
- `[workloads.metrics]` shows what a vLLM server (tokens/s, requests, KV cache) or Ollama (loaded
  models) reports. The host's CPU and network are shown on Linux. What is not measured is left out
  ([decision record](docs/decisions/0002-dashboard-metrics.md)).
- **What things are**: `description` in a workload says in a sentence what it is, and the dashboard shows
  it on the card and in the drawer. Short texts explain pools, workloads, holders and reservations. The
  chart of a pool shows the memory in use or promised, and as a dashed line the limit up to which
  ballastd starts something.
- **Details of a workload** in a drawer on the dashboard: memory now, its highest and its course, use, leases,
  running time, recent events, dependencies, command, and what a vLLM server reports (tokens per second and
  in total, requests, KV cache). New: `GET /workloads/{id}`. The history is in memory only.
- `[workloads.metrics] api_key_env` names a variable with the key of a model server that asks for one.
- **`ballast optimise`** and **Optimise** on the dashboard free the memory of idle workloads. A plan
  first says what would stop and what that frees; nothing stops before you agree, and what was used
  in the meantime is skipped. A workload is idle only if its server proves it (vLLM today). By
  default an idle workload is offered, also one with a lease, but not if it is recently active (used 3
  times or more within the last hour; `recent_uses`, `recent_within_s`). `reclaim_idle = false` in its
  policy pins it. The plan says why each one stays. `[daemon] optimise_policy = "off"` turns it off.
  Cards show "In use", "Idle" or "Use not
  known", and the tray says when there is memory to free. New: `POST /optimise/plan`,
  `POST /optimise/apply`, `[daemon] idle_after_s`, `[policies.X] reclaim_idle` and `idle_after_s`, and `use` per workload in `GET /status`
  ([decision record](docs/decisions/0004-optimise.md)).
- `depends_on` in a workload says which others it uses. The graph shows it, and plans, the
  dashboard and the tray name what depends on a workload before it is stopped. It changes no decision.
- `[api] allowed_origins` for a reverse proxy that changes the `Host` header. It needs tokens.
- `POST /drain` accepts `approved`, the lease and reservation ids that may end. If anything else is
  held by then, nothing ends (`drain_not_approved`). The dashboard and the tray send what they showed.
- `GET /about` and `GET /activity`; `GET /status` has `endings`, and `dependants` and `domains`
  per workload and pool.

### Changed

- `GET /profiles` shows `[hidden]` for values in `argv` that look like secrets.
- With a read token the dashboard's controls are off and say why, instead of failing when used.
- ballastd has a logo, a sailboat with a ballast keel, on the dashboard and in the tray. The tray
  and the browser tab show it in green, amber or red (`web/status-*.png`, instead of `icon.svg`).

### Fixed

- **The dashboard works from another machine.** With tokens set, actions on `/ui` opened at the
  daemon's own address, such as a VPN address, were refused with "origin not allowed". A valid
  token is still required, and nothing changes without tokens. The refusals now say what to do.
- A client token with a character that an HTTP header cannot carry, such as a line break, is
  refused without being shown. The error of Python's HTTP library quoted it.

### Known limits

- ballastd isn't on PyPI yet; [docs/SETUP.md](docs/SETUP.md) installs it from the repository.
- Only vLLM reports enough to prove that a workload is idle. Ollama and all others are "use not known", and
  stay loaded.
- The recent uses and the figures in the drawer are kept in memory and start again with the daemon.
- **GNOME** shows tray icons only with the AppIndicator extension (Ubuntu ships it). Without
  it, `ballast tray` says so; use the dashboard at `/ui`.
- **On Linux** the tray needs PyGObject and AppIndicator from the distribution, so its
  environment has to see the system's Python packages.
- **Tested by hand** before this release: the daemon, dashboard and tray on Linux (DGX Spark), and the
  dashboard and tray on macOS 27 (M2 Pro) with real clicks. On Windows 11 the tray's menu and dialogs
  were tested from code, not yet with a mouse. Live figures were tested with vLLM, not with a real Ollama.

## [0.3.0] - 2026-12-23

ballastd now runs workloads on macOS and Windows as well as Linux, and has a web GUI
and agent plugins.

### Known limits

- **Microsoft Store Python (Windows)**: ballastd refuses to run workloads on it; use a
  Python from python.org or uv. A workload that starts a Store program (such as the
  Store's Python) can't contain it, because Windows keeps it out of the workload's job.
  Such a workload stays charged until ballastd is restarted, even after it has ended.
- **Windows** has no Docker workloads, Unix sockets, `--env-file`, `ballast service` or
  PSI guard, and workloads end with the daemon. **macOS** has no Docker workloads, cgroup
  targets, VRAM pools or PSI guard.
- **AMD per-process memory on Linux** is tested with fixtures only, not yet on real
  hardware.
- ballastd isn't on PyPI yet; [docs/SETUP.md](docs/SETUP.md) installs it from the repository.
- **macOS and Windows** were last fully tested on a pre-release commit, four commits
  before the 0.3.0 release commit. Those four commits change documentation, CI,
  package metadata and tests, and remove unused code; none of them changes the
  macOS or Windows code.

### Added

- **Setup guide** ([docs/SETUP.md](docs/SETUP.md)): install from the repository, add
  workloads, connect an agent, and choose tokens and how other machines may connect.
  The install commands no longer name PyPI, where ballastd isn't published yet.
- `ballast service install` on macOS uses `~/.config/ballastd/ballastd.env` by itself if it
  exists, as on Linux. Installing again without `--env-file` turned token auth off. On both
  it now keeps the token file of the installed service, and refuses to replace a service
  whose tokens somebody set up in it in another way. On Linux a file named with
  `--env-file` is now required, as on macOS: without it the service doesn't start, instead
  of running without tokens.
- `ballast serve --uds PATH` records in `PATH.lock` which socket it made, and after a crash
  replaces only that one, now also on macOS. SIGTERM removes the socket, as it always should
  have. `serve` refuses to start over any other socket.
- `ballast mcp --token-env NAME` with an explicit endpoint no longer sends the token of
  another variable such as `BALLASTD_TOKEN` if `NAME` is a variable of your own and is empty.
  `ballast mcp --no-token` sends none at all; `ballast mcp config --no-token` now writes it.
- **Workloads on macOS**: `ballast serve` runs `driver = "process"` on macOS.
  - Each workload gets a session and process group of its own. A stop is SIGTERM,
    then SIGKILL after the grace period, and is reported only once `killpg` and
    `ps` agree that no member is left.
  - Usage is the resident memory of the group's largest process and lowers what a
    lease still owes. Sums are not used, because `ps` counts shared pages in every
    process. Of several `pid` reservations only the largest is credited.
  - A group whose id may have been reused is never signalled. Its charge stays held
    until the group is gone.
  - Availability comes from `vm_stat`, capacity from `hw.memsize`.
  - A launch record in `<state_dir>/launches`, written before any workload code
    runs, lets a restarted daemon find and stop a launch it never bound.
  - Docker workloads, cgroup targets, VRAM pools and the PSI guard are not
    available there.
- **Native Windows daemon** (`ballast serve`), using only the standard library. CI tests
  it against simulated Win32 calls; it was verified on Windows 11 with an RX 9070 XT.
  - The `process` driver runs every workload in a Job Object. Stop and evict end
    the whole job, and workloads end when the daemon exits, even if it crashes during
    a launch. `.bat` and `.cmd` files are refused.
  - What a packaged program starts outside its job is found and put into it, going by the
    job's own notifications and process creation times, so a reused PID never leads to
    another program's process. If that fails, the workload stays charged until the daemon
    is restarted. On Windows 11 the children of the Microsoft Store's Python were found, but
    Windows refused to put them into the job. A packaged program cannot be a workload itself.
  - The `process` driver is refused if ballastd runs on the Microsoft Store's Python,
    whose children Windows keeps out of Job Objects; `doctor` fails there. Use a Python
    from python.org or uv.
  - Memory probes: physical memory, working sets, and total and per-process VRAM of
    AMD, NVIDIA and Intel cards. `init --detect` and `doctor` use them too.
  - The state directory and store are locked with `msvcrt.locking`.
  - Docker workloads, the `demo` driver, `calibrate`, Unix sockets, `--env-file`,
    `ballast service` and the PSI guard remain unavailable there.
- **AMD per-process VRAM and GTT (Linux)**: workloads and attributed reservations on
  AMD GPUs are credited what they really use, as on NVIDIA, instead of being held in
  full on top of it. Figures come from DRM fdinfo (`/proc/<pid>/fdinfo`, Linux 5.19 or
  later, no external tools), each DRM client counted once, with `amd-smi process
  --json` as a fallback for unreadable processes. What can't be measured stays
  charged in full and never fails a sweep. Verified with unit tests and fixtures
  only; verification on real Linux AMD hardware is pending.
- **Web GUI** at `GET /ui`, served by the daemon from files in the package, with a
  strict Content-Security-Policy and nothing loaded from other hosts. It shows pools,
  workloads, leases and reservations, and can start, stop, evict, renew, release,
  reserve and drain with the caller's own token, which stays in `sessionStorage`.
  The files load without a token; every API route is gated as before.
- `POST /leases` and MCP `acquire_lease` accept `approved_victims`, the only workloads
  the request may evict. If making room needs others, it is refused with
  `eviction_not_approved` (409) before anything is stopped. Without it nothing changes.
- `GET /status` and MCP `get_status` report `host_os` (operating system, kernel
  release and architecture).
- **Plugins** for Claude Code (`plugins/claude-code`) and for ChatGPT and Codex
  (`plugins/chatgpt`, portable Agent Plugins format). Each packages the existing
  `ballast mcp` server with a `ballastd` skill. Local installation only, see
  `docs/PLUGINS.md`; nothing is submitted to a public directory.
- `scripts/check_release_package.py` builds the wheel and sdist, checks their
  metadata and contents, and runs `ballast` from the wheel in a clean virtual
  environment. It never uploads. CI runs it in place of the plain build.

### Changed

- `ballast service uninstall --drain` drains only the daemon that the installed service
  runs, whatever `BALLAST_URL` or `BALLAST_UDS` say, and gives it a token only after it
  confirmed its process ID (new: `GET /health?pid=N`). It fails without draining if that
  daemon can't be determined or doesn't answer.
- The version is set in one place, `src/ballastd/__init__.py`. The package metadata,
  `--version`, the API, the MCP server and generated service files all take it from there.
- `ballast init` writes `driver = "process"` on macOS (was `fake`), and
  `init --detect` finds the Apple Silicon GPU. `doctor` accepts such a config and
  warns about docker workloads.
- Package metadata: keywords, more classifiers and project URLs, an explicit sdist
  file list, and `hatchling>=1.27`. The licence classifier is gone because the
  SPDX `license` field replaces it. README links are absolute, so they also work
  on a package index.

### Removed

- Code that nothing used: the `SystemdDriver` class (no configuration could select it),
  the `is_ready` helper of the drivers, the listing of `dmem` regions, two memory readers,
  six API schema classes that no route used, and the constant `ballastd.lease.NEVER`. No
  command, route, MCP tool or setting changes.

### Security

- Starlette, which ballastd imports directly, is now a declared dependency, and the lowest
  accepted versions are `fastapi>=0.133`, `starlette>=1.7` and `click>=8.2`. The FastAPI
  versions allowed before could bring in a Starlette with published vulnerabilities. The
  test suite passes with the lowest accepted version of every runtime dependency.
- Dependabot looks every week for new versions of the GitHub Actions, which the workflows
  now name by their commit, and for Python packages that the accepted versions exclude.
  Security updates are proposed at any time.

## [0.2.0] - 2026-12-21

### Added

- **Observed vs conservative headroom telemetry**: pools in `GET /status` and
  MCP `get_status` gain `capacity_bytes`, `observed_headroom_bytes`
  (`observed_available + release_credit - debt`, before reservations),
  `admissible_bytes` (`headroom - floor`, the largest new charge that fits
  without eviction; negative below the floor), `reservation_debt_bytes` (the part
  of `reserved_bytes` still held) and `unattributed_reserved_bytes`.
  `headroom_bytes` is `observed_headroom - reservation_debt` and still what every
  gate uses. `ballast status` shows `admissible=`, with active reservations also
  `reservation_debt=`, and only with unattributed ones `observed_headroom=` and a
  one-line note.
- **Attributed reservations**: a reservation can name the cgroup or process that
  uses its memory. It then holds only `max(0, bytes - usage)`, measured on every
  sweep like a workload, instead of being counted twice.
  - `ballast reserve SIZE -- CMD` runs CMD in a transient systemd user scope and
    attributes the reservation to it (`--no-scope` or `BALLAST_SCOPE=0` turns this
    off). `--cgroup PATH` and `--pid PID` name a job that already runs.
  - `POST /reservations` and MCP `reserve_memory` accept `cgroup` or `pid`, plus
    `boot_id` (refused if it isn't the daemon host's).
    `POST /reservations/{id}/attribution` names the target afterwards, once.
  - Without a measurable target the reservation is held in full, as before, and
    is shown as `unattributed` in the API, CLI and audit log. Targets that overlap
    a workload or another reservation are refused, or left unmeasured if the
    overlap appears later.
  - A target is one instance: a cgroup is recorded with its inode, a process with
    its start time, and a later one at the same path or PID isn't credited. A
    process is credited its proportional share (`Pss_Anon`) of anonymous memory, so
    a fork's shared pages count once.
  - State store schema v4 (forward-only from v3; existing reservations stay
    unattributed). New audit event `reservation.attribute`; `reservation.*` lines
    gain `attribution` and `reservation_debt`.
- **Sweep health in status**: `GET /status` gains `last_sweep_at`,
  `last_sweep_age_s`, `last_sweep_error` and `sweep_stale`, and `ballast status`
  prints `SWEEP FAILING` or `SWEEP STALE` when the figures are old. Age and error
  cover periodic sweeps and those made for requests, also in `/ready`.
- **Reservation audit telemetry**: `reservation.create|renew|release|expire`
  lines carry their pool's `observed_available`, `debt`, `reserved`,
  `observed_headroom`, `headroom` and `floor` (`pool:bytes`, observed at the
  last probe sweep). `reservation.renew` also gains `pool` and `bytes`.
  Reservations dropped by crash recovery are now audited too:
  `reservation.expire`, or `reservation.release` with `reason=previous_boot`,
  `clock_reset`, `unknown_pool` or `exceeds_pool`; their telemetry is `pool:-`.
- **Workload readiness probes**: `[workloads.readiness]` with `kind = "http"`
  (loopback `http://` URL, `status_min`/`status_max`, default 2xx) or
  `kind = "tcp"` (loopback `host`, `port`), plus `interval_s`/`timeout_s`
  (0.05-300 s, shorter than `startup_timeout_s`), validated strictly at load.
  A probed workload stays `starting` (full charge, startup slot; last probe
  result in `GET /status` `workloads[].readiness` and `ballast status`) until
  the probe passes; a dead process or `startup_timeout_s` fails it with
  verified release and the probe result as the reason. Crash recovery resumes
  probing a surviving STARTING workload in the background for the rest of its
  budget (outcome `readiness_resumed`) instead of stopping it after 30 s.
  A probing workload can be stopped, released and drained like a running one;
  its lease expiring (also across a restart) stops it at once
  (`reason=expired_while_starting`); SIGTERM/shutdown ends probing promptly
  and leaves the workload `starting` for the next start to resume. HTTP probes
  read only the status line within one `timeout_s` deadline (streaming bodies
  are fine; a trickling peer cannot outlast it).
  `GET /profiles` gains `readiness` and `acquire_timeout_s`. Profiles without a
  probe behave as before.
- **Decision audit log**: `ballastd.audit` INFO lines
  (`event=... key=value`, single-line, JSON-quoted values) for lease
  acquire/renew/release/expire, reservation create/renew/release/expire,
  evictions (victim, charge, reason, per-pool required/headroom/recovered),
  workload reserved/starting/ready (`elapsed_s`)/stopping/stopped/failed/
  start_failed, and drain begin/end. `ballast serve` always logs them
  (`--no-audit-log` to disable) and now prints the level name.
- **`ballast lease acquire|renew|release|list`**: standing leases from the
  CLI (owner default `cli-<user>`); `--ttl`/`--idle-ttl` take seconds or
  `never`. `POST /leases`, `activate` and MCP `acquire_lease` accept
  `"never"` to disable a profile's default timer. `lease acquire` and `run`
  extend the client timeout to the profile's `acquire_timeout_s` unless
  `--timeout` is given; the `ballast mcp` HTTP proxy's `acquire_lease` does
  the same per call. Audit lines are emitted only after the decision commits.
- **Memory reservations**
  - Reservations hold memory for work ballastd does not launch (renders,
    benchmarks). They live in a new `reservations` table (schema v3, a
    forward-only migration from v2) and persist across restarts. Recovery drops
    reservations from a previous boot, expired ones, and ones that no longer
    fit the topology.
  - Active reservations count against headroom for `POST /plan`, `POST /leases`
    and other reservations. The pure ledger tracks them, and they lock their
    pool while their evictions run. Pool status gains `reserved_bytes`, and
    `GET /status` gains a `reservations` list.
  - Creating one (`evict`, default true) evicts lower-priority evictable
    workloads, with verified release, before the memory is granted.
    `evictable = false` workloads and safety floors are respected. With
    `evict=false`, or when the request is infeasible, it is refused with HTTP
    409 `insufficient_memory`.
  - Reservations expire after `ttl_s` (default 300, at most 86400) unless
    renewed. The reaper and every sweep expire them.
  - HTTP: `POST /reservations` takes `bytes` or `size` (e.g. `"12GiB"`, exactly
    one), plus `pool` (optional on single-pool hosts), `owner`, `ttl_s`,
    `label` and `evict`. Also `GET /reservations`,
    `POST /reservations/{id}/renew` (the owner must match; optional `ttl_s`)
    and `DELETE /reservations/{id}` (owner in the body).
  - MCP tools: `list_reservations`, `reserve_memory`, `renew_reservation`,
    `release_reservation`.
  - `ballast reserve SIZE [--pool] [--owner] [--ttl] [--renew-every] [--label]
    [--no-evict] [--json] [-- CMD...]` exports `BALLAST_RESERVATION_ID` (and
    `_POOL`, `_BYTES`) to CMD and renews every TTL/3 (clamped to
    0.05 s–60 s). It always releases on exit or SIGINT/SIGTERM and forwards
    CMD's exit status. Without CMD it holds until signalled. `ballast
    reservations` lists them, and `ballast status` shows `reserved=`.
- **Clean teardown**
  - `POST /drain` (mutate scope; `{"close": true}` keeps refusing new work
    until restart) releases every reservation and stops every leased workload
    through the verified-release path. It returns `released_leases`,
    `released_reservations`, `stopped_workloads`, `errors` and `ok`. While it
    runs, new leases and reservations get 503 `draining`. Also available as
    the MCP tool `drain` and as `ballast drain [--close] [--json]` (exit 1 on
    errors).
  - `ballast service uninstall --drain [--force]` drains the running daemon
    before stopping, disabling and removing the unit. If the drain fails, it
    fails closed (exit 3/4/5/1, the unit stays installed) unless `--force`.
    Without `--drain` the behavior is unchanged.
- **Client connection discovery** (`clientconf.py`)
  - Endpoint order: flags, then `BALLAST_UDS`/`BALLAST_URL`, then `[api]` of
    `~/.config/ballastd/ballastd.toml` (wildcard binds map to loopback), then
    the default.
  - Token order: `--token`, then `BALLAST_TOKEN`/`BALLASTD_TOKEN`, then the
    role's daemon variable (read commands: `BALLASTD_READ_TOKEN`, then
    `BALLASTD_MUTATE_TOKEN`; mutating commands: `BALLASTD_MUTATE_TOKEN`), then
    the same names from `~/.config/ballastd/ballastd.env`.
  - The env file goes through the `serve --env-file` checks. An insecure or
    malformed file is ignored with a warning that never contains a value, and
    unrelated keys are skipped without being named.
  - `ballast service install|print` keeps `--host`/`--port` and the config's
    `[api]` from drifting apart: equal flags are dropped, and differing ones
    get a note.

- **macOS (Phase 3)**
  - `ballast serve --env-file PATH` reads bearer tokens from a strict
    `KEY=VALUE` file (`envfile.py`). It is opened with `O_NOFOLLOW` (and
    non-blocking) and checked on the open descriptor: a regular file owned by
    the daemon's user, no group/other permission bits, at most 64 KiB. Only the
    `--read-token-env` / `--mutate-token-env` names are accepted; malformed
    lines, duplicate or unknown keys, and a variable set both in the
    environment and in the file fail with exit 2 (`env_file_invalid`) without
    echoing any value. Values are never exported to `os.environ`, so workloads
    cannot inherit them.
  - `ballast service install|print --platform launchd --env-file PATH` passes
    `--env-file PATH` in `ProgramArguments` (launchd has no `EnvironmentFile`);
    `install` checks the file as `serve` would before registering the agent.
    Tokens are never written into the plist. systemd keeps `EnvironmentFile=-`.
  - `ballast init` on macOS defaults to the `fake` driver (the only one that
    runs there), so `init --detect` -> `doctor --config` passes; `--driver
    process` still renders a Linux template. `doctor`'s macOS platform warning
    now says macOS works as a client and can serve locally with `fake`.

- **Install and onboarding (Phase 1)**
  - `ballastd` console script, an alias of `ballast`.
  - `cgroup_parent = "auto"` (`delegation.py`): it resolves to
    `<delegated unit cgroup>/workloads`, with the daemon in a `supervisor`
    leaf. `ballast doctor` checks the delegated subtree (and `--config` now
    also reads `BALLASTD_CONFIG`). `ballast init --detect` writes `auto` when
    systemd user delegation is available, and `serve` refuses an unresolvable
    `auto` with exit 2.
  - `ballast service install|uninstall|status|print` (`service.py`): a systemd
    user or system unit with `Delegate=yes`, `DelegateSubgroup=supervisor` and
    `KillMode=process`, or a macOS launchd LaunchAgent/Daemon rendered with
    `plistlib`. Writes are atomic, `--dry-run` changes nothing, foreign units
    aren't overwritten without `--force`, and `install` prints a linger hint
    when lingering is off.
  - `ballast mcp config --client claude-code|codex|cursor|generic` for stdio
    and streamable HTTP. The snippets reference `BALLASTD_TOKEN`, which the
    CLI client now reads as well as `BALLAST_TOKEN`.
  - `ballast init -o` creates missing parent directories (mode 0700).

- **M1 — Core ledger, schemas, store, and formal model**
  - Bounded TLA+ specification (`formal/BallastdLedger.tla`) and 11 negative
    witness configs verifying headroom accounting, startup gating, verified
    release credit, timer invariants, and crash recovery.
  - Pure core domain modules (`topology`, `lifecycle`, `ledger`, `lease`,
    `workload`, `strict`, `config`) modeling unified (UMA) and split
    (VRAM + RAM) memory pools with strict Pydantic models forbidding unknown
    fields.
  - Fail-closed SQLite WAL state store (`store/`) with exact-schema validation
    and forward-only migrations.
- **M2 — Orchestrator, probes, drivers, API, CLI, and MCP**
  - Async orchestrator (`orchestrator/`) with deterministic eviction planner,
    PSI/refault thrash guard, TTL/idle/orphan lease reaper, and WAL crash
    recovery.
  - Linux host probes (`probes/`: UMA `/proc`, cgroup v2, NVML, ROCm sysfs,
    hardware detector) and argv-only drivers (`drivers/`: `process`, `demo`,
    `fake`, plus `docker` and `systemd` driver implementations).
  - Local FastAPI HTTP API (`api/`) on loopback + optional mode-0600 Unix
    socket with scoped bearer auth (`read` / `mutate`), fail-closed non-loopback
    bind refusal, and authenticated `GET /doctor`.
  - JSON-RPC 2.0 MCP server (`mcp/`) over stdio and streamable HTTP (`/mcp`)
    exposing `get_status`, `plan_workload`, `acquire_lease`, `release_lease`,
    and `doctor`.
  - `ballast` CLI (`serve`, `status`, `plan`, `run`, `init --detect`, `doctor`,
    `calibrate`, `config check`, `state check`, `mcp`) with stable exit codes
    and real-daemon E2E verification (`tests/test_e2e_daemon.py`,
    `docs/verify-ballastd.md`).
- **M2 hardening & release preparation**
  - Exclusive state-directory lock (`store/lock.py`), `launch-context` tracking,
    `ScopeOwner` reclaim for unbound `STARTING` launches, UDS ownership locking,
    and fail-closed inconsistency tracking.
  - GitHub Actions CI workflow (`.github/workflows/ci.yml`) covering Python
    3.11/3.12 lint, typecheck, tests, packaging build, OSS hygiene scan
    (`scripts/check_hygiene.py`), and TLC formal verification.
  - Community and security documentation (`CONTRIBUTING.md`, `SECURITY.md`,
    `CHANGELOG.md`).

### Fixed

- **Unified-memory GPU allocations were missed**: on DGX Spark / GB10,
  `cudaMalloc` takes system RAM that no cgroup is charged for, so
  `memory.current` missed most of a model's memory and the workload kept owing
  what it already used. NVML's per-process figures are now added for every process
  in the scope (native and Docker). VRAM of discrete GPUs is not affected. A
  missing or `[N/A]` figure keeps the charge held and logs a warning. NVML is read
  before and after host memory and the lower figure counts, so memory that moves
  between the two during a sweep (or a `calibrate` sample) isn't added up twice.
- **Page cache counted as used**: usage is now
  `max(0, memory.current - inactive_file)`. Shared memory still counts. If
  `memory.stat` can't be read, all of `memory.current` counts. Memory in use by
  workloads is never reported as available too, so a warm cache can't fail a sweep.
- **`ballast calibrate --cgroup`** recommends a charge from the highest combined
  sample (working set plus unified-memory GPU) instead of `memory.peak`, which
  included page cache and missed GPU memory. `--json` gains
  `cgroup_working_set_bytes`, `cgroup_gpu_bytes` and `gpu_problem`.
- **Web pages could change state through a browser**: only `/mcp` checked
  `Origin`. Every method but `GET`, `HEAD` and `OPTIONS` now refuses a non-loopback
  `Origin` and, without tokens over TCP, a non-loopback `Host` (DNS rebinding) with
  403.
- Reservations/drain hardening after review:
  - Runtime shutdown now waits for in-flight reservation admissions and
    drains before closing the state store.
  - `drain {"close": true}` closes admission only after a clean drain, so a
    failed `service uninstall --drain` no longer wedges the daemon. `/ready`
    gains an `admission` check that fails while draining or closed.
  - Recovery drops reservations timestamped ahead of the monotonic clock
    (a reboot under a constant boot id: `--fake`, macOS).
  - The v2->v3 migration uses frozen DDL.
- Client:
  - `ballastd.env` tokens are no longer sent to an explicit
    `--url`/`--uds`/`BALLAST_URL`/`BALLAST_UDS` endpoint.
  - `ballast mcp` resolves its endpoint and token like the other commands.
  - `service uninstall --scope system --drain` reads `/etc/ballastd`.
  - `status --state` no longer resolves a daemon.
  - Every spelling of an unspecified IPv6 bind address maps to `[::1]`.
- `ballast reserve`/`run`:
  - `--ttl` below 1 ms is rejected.
  - The default renewal period stays below the TTL.
  - Renewal treats 401/403 as fatal and gives up once no renewal has
    succeeded for a full TTL.
  - Unexpected errors no longer kill the renew thread silently.
  - `service uninstall --drain --json` includes the drain report in
    `error.details`.

- Interrogate review of the Phase 3 `--env-file` work:
  - An unknown variable name is no longer echoed: a bare padded base32/base64
    token (`MZXW6===`) parses as `KEY=` and would have reached stderr or the
    launchd log.
  - `service install` for launchd now also validates the token values (length,
    commas, printable) and bind safety (`--host` or the config's `api.host`), so
    an empty file, missing `--env-file` or short token on a non-loopback bind
    fails at install with exit 2 instead of a `KeepAlive` crash loop.
  - `os.fstat`/`os.read` errors on the token file exit 2 (`env_file_invalid`)
    instead of a traceback.
  - `serve --env-file` no longer lets Click stat the path first, so a directory
    or symlink-to-directory gets the same `env_file_invalid` error.
  - `service --env-file` refuses `""`, `.` and `..` components (checked
    lexically, never resolving symlinks).

- Interrogate review of the Phase 1 install flow:
  - `ballast service`: `--env-file` and log directories must be absolute
    paths, and `--env-file` was refused for launchd (Phase 3 now passes it to
    `serve --env-file` instead). A `$` in the executable
    path is no longer doubled (systemd never expands `argv[0]`). User units
    no longer get `After=network-online.target`. Plists carry a generator
    marker, so a hand-written plist with the same label counts as foreign.
    They also set `AbandonProcessGroup`, and `--no-enable` now sets
    `RunAtLoad` false.
  - `uninstall` stops nothing when no unit is installed and never deletes a
    foreign file or symlink. It keeps the unit and fails when deregistration
    fails; "not loaded" counts as already removed.
  - `install` checks platform and privileges before the config, and
    `status` reports service-manager errors.
  - `ballast mcp` builds its daemon client only when serving and has a
    `--token-env` option, which stdio snippets pass on. Snippet URLs are
    strictly validated, and rejected credentials are never echoed.
  - `cgroup_parent = "auto"`: self-migration needs an exact, readable
    `cgroup.procs` membership. The `workloads` child is prepared and verified.
    Delegation checks require a writable slice for non-root users, and a
    root doctor no longer reports OK without `/system.slice`.
  - `serve` validates `--no-tcp`, tokens and bind safety before touching
    cgroups.

- The formal-action table in the orchestrator engine docstring now matches the
  actions in `formal/BallastdLedger.tla`, and a test keeps the two in sync.
