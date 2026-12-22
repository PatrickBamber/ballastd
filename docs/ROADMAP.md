# Roadmap

What comes after v0.2.0, ordered by dependency. There are no dates. What v0.2.0
itself covers is fixed in [SCOPE.md](../SCOPE.md).

A phase is done when its exit criteria pass on the hardware it names. Fixtures
and simulated hosts keep CI honest, but they never count as hardware
verification.

## Order

| Phase | Milestone | Depends on | Verified on |
| --- | --- | --- | --- |
| A | [macOS workloads](#phase-a-macos-workload-management) | v0.2.0 | Apple Silicon Mac |
| B | [Windows daemon and GPU probes](#phase-b-windows-daemon-and-gpu-probes) | A: workload scopes that aren't cgroups | Windows 11 with a discrete AMD and a discrete NVIDIA GPU |
| C | [Linux AMD per-process VRAM](#phase-c-linux-amd-per-process-vram) | v0.2.0 only; can run in parallel with A and B | CI fixtures; Linux AMD host pending |
| D | [Local web GUI](#phase-d-local-web-gui) | A–C for final per-platform usage fields | Any host that runs the daemon |
| E | [PyPI distribution](#phase-e-pypi-distribution) | D: the wheel has to contain the GUI files | Clean environments on Linux, macOS and Windows |
| F | [Agent plugins and skills](#phase-f-agent-plugins-and-skills) | E: plugins need an installable `ballast` | Claude Code, ChatGPT/Codex |

A pending Linux AMD hardware check doesn't block D–F. It stays listed as
unverified until it has been done.

These rules hold in every phase:

- Memory is credited back only after verified release.
- Unknown usage is never zero: the charge stays held.
- Drivers launch argv only, never a shell.
- Platform code stays behind the existing `Driver` and probe protocols, and every
  module still imports on every OS.

## Phase A: macOS workload management

Today the macOS daemon runs only the `fake` driver.

- **Unified memory probe:** capacity from `sysctl`, availability from `vm_stat`,
  reported as one unified pool.
- **Process-group driver:** argv-only launch in a new process group, graceful stop,
  then kill. It needs a scope identity that isn't a cgroup path, which Phase B
  reuses.
- **Verified release without cgroups:** a child can leave its process group, so an
  empty group alone doesn't prove release. Descendants must be tracked, and the
  charge stays held while any of them may be alive.
- **Pressure guard:** macOS has no PSI. Use a native memory-pressure signal, or
  report the guard as unavailable.

Exit criteria, on an Apple Silicon Mac: a real workload is launched, leased,
evicted and drained; its memory is credited only after release; a daemon restart
adopts or safely stops it; `ballast doctor` passes with the new driver.

## Phase B: Windows daemon and GPU probes

Today Windows is client only.

- **State and locking:** Windows file locking for the state directory, and
  equivalents for the POSIX ownership and permission checks, still failing closed.
- **Host RAM:** availability from `GlobalMemoryStatusEx`, which `init` and `doctor`
  already use for total memory.
- **GPU memory:** WDDM figures from PDH counters, per adapter and per process, for
  AMD and NVIDIA. NVML alone isn't enough, because it doesn't report per-process
  memory under WDDM.
- **Job Object driver:** argv-only launch into a Win32 Job Object that children
  can't break away from. Release is verified once the job has no processes left.
  Workloads must survive a daemon restart, so `KILL_ON_JOB_CLOSE` can't be used,
  and recovery has to find surviving workloads again.

Exit criteria, on Windows 11, once with a discrete AMD GPU and once with a discrete
NVIDIA GPU: a GPU workload is launched, measured, evicted and recovered after a
daemon restart, and its measured VRAM matches a known allocation.

## Phase C: Linux AMD per-process VRAM

Today only the pool's free VRAM is observed on AMD, and a workload's VRAM charge
stays held in full.

- **Primary source:** DRM `fdinfo` (`drm-memory-vram`, `drm-memory-gtt`) of every
  process in the scope. Newer kernel documentation calls `drm-memory-*` a
  deprecated alias of `drm-resident-*`, so accept both but never add them up.
- **Deduplication:** duplicated and shared file descriptors repeat the same
  figures. Count each `drm-client-id` once per device (`drm-pdev`).
- **Optional fallback:** `amd-smi process --json`, when it is installed and `fdinfo`
  has no usable figures. The two are never combined.

Exit criteria: parsing, deduplication, unreadable processes and the fallback are
covered by fixtures in CI. **Hardware verification stays pending** until this has
run on a Linux AMD host, including a check that ROCm compute allocations appear in
`fdinfo`.

## Phase D: Local web GUI

- A loopback HUD served by `ballastd`, showing status, each pool's headroom
  breakdown, workloads, leases and reservations.
- Zero build: static files in the package, with no Node toolchain, CDN or other
  external requests.
- It uses the existing HTTP API and accounting fields and calculates no headroom of
  its own. Stale or failing sweeps are clearly visible.
- Bearer auth, `BrowserGate` and the bind rules apply unchanged. `GET` routes still
  never change state.

Exit criteria: the figures match `ballast status --json` on a running daemon, with
and without tokens, and the page works offline.

## Phase E: PyPI distribution

- Wheel and sdist checks in CI: metadata, contents (including the GUI files) and a
  build from the sdist. CI already builds both.
- Install checks in isolated environments with `uv tool install` and `pipx`,
  outside the checkout: both entry points, `init --detect`, `doctor` and a `fake`
  daemon.
- Publishing to PyPI, **only after explicit maintainer approval**.

Exit criteria: the README's install command works on a clean machine from the
published package.

## Phase F: Agent plugins and skills

Packaging around the existing MCP server, with no second implementation of its
tools:

- **Claude Code:** a plugin with the MCP configuration and a skill.
- **OpenAI ChatGPT/Codex:** a portable Agent Plugin with the MCP configuration and a
  skill.
- Both skills teach the same workflow: plan before acquiring, reserve memory for
  work ballastd doesn't launch, and always release.
- Plugins refer to tokens by environment variable and never contain them.

Exit criteria: from a clean install in each client, an agent plans, acquires and
releases a lease against a local daemon.

## Verification matrix

Status after v0.2.0. Update a row only when the check has been run.

- **Verified**: run on that real hardware.
- **CI only**: covered by fixtures or a simulated host, not run on that hardware.
- **Planned**: not implemented yet.
- **–**: doesn't apply.

| Capability | Linux UMA (NVIDIA GB10) | macOS (Apple Silicon) | Windows 11 (AMD/NVIDIA) | Linux AMD |
| --- | --- | --- | --- | --- |
| Client commands | Verified | Verified | CI only | CI only |
| Daemon, API and leases | Verified, `process` driver | Verified, `fake` driver only | Planned (B) | CI only |
| Service install and lifecycle | Verified, systemd | Verified, launchd | – | CI only |
| Real workload launch and verified release | Verified | Planned (A) | Planned (B) | CI only |
| Host or unified memory probe | Verified | Planned (A) | Planned (B) | CI only |
| Pool-level GPU memory | – (unified pool) | – (unified pool) | Planned (B) | CI only |
| Per-process GPU memory | Verified, NVML | Planned (A) | Planned (B) | Planned (C), **hardware unverified** |

**Linux AMD hardware is unverified throughout.** Nothing in that column has been run
on a real Linux AMD host. Linux with a discrete NVIDIA GPU has no column of its own:
it is supported, but so far CI only.

The macOS results are from 21 December 2026 on a MacBook Pro (M2 Pro, 16 GiB) with
`driver = "fake"`: LaunchAgent install, status and uninstall; live `/health`,
`/status` and `/doctor`; `ballast run`; lease acquire and release over HTTP; and
read and mutate tokens from a mode 0600 env file, with unauthenticated requests
refused with 401. The `fake` driver launches no workloads and measures no real
memory.
