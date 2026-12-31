<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/PatrickBamber/ballastd/main/docs/assets/banner-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/PatrickBamber/ballastd/main/docs/assets/banner-light.svg">
    <img alt="ballastd" src="https://raw.githubusercontent.com/PatrickBamber/ballastd/main/docs/assets/banner-light.svg" width="100%">
  </picture>
</p>

<p align="center">
  <strong>Run local AI models without running out of memory.</strong><br>
  ballastd is a small daemon that decides which model, speech service or other heavy program
  gets your computer's memory, and when. It works on one computer, and one dashboard can show
  all of yours.
</p>

> **Never stops or kills your other apps by default.** ballastd only stops workloads it manages
> and commands you start through it, for example to make room or when a lease ends. Heavy
> programs started without it are at most lowered in priority,
> [unless you choose otherwise](https://github.com/PatrickBamber/ballastd/blob/main/docs/how-to/guard-heavy-work.md).

<p align="center">
  <a href="https://github.com/PatrickBamber/ballastd/actions/workflows/ci.yml"><img alt="CI status" src="https://github.com/PatrickBamber/ballastd/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://github.com/PatrickBamber/ballastd/releases/latest"><img alt="Latest release" src="https://img.shields.io/github/v/release/PatrickBamber/ballastd"></a>
  <a href="https://github.com/PatrickBamber/ballastd/blob/main/LICENSE"><img alt="Licence: Apache-2.0" src="https://img.shields.io/badge/licence-Apache--2.0-blue"></a>
  <a href="https://github.com/PatrickBamber/ballastd/blob/main/pyproject.toml"><img alt="Python 3.11 or later" src="https://img.shields.io/badge/python-3.11%2B-blue"></a>
</p>

Version **0.7.0, alpha**. Apache-2.0. Interfaces may still change between minor versions.

## Quick start

You need Python 3.11 or later and [uv](https://docs.astral.sh/uv/):

```sh
uv tool install "ballastd[links]"
ballast demo
```

Then open `http://127.0.0.1:17433/ui`. These are three made-up machines: the demo starts no programs,
measures nothing and needs no hardware, configuration or token. It does not touch a real
daemon. Press Ctrl+C to end it.

![The ballastd dashboard: memory pools and running workloads](https://raw.githubusercontent.com/PatrickBamber/ballastd/main/docs/images/dashboard.png)

*The dashboard, with made-up example data.*

`pipx install "ballastd[links]"` works too. For the icon next to the clock, install `"ballastd[links,tray]"`.
To install from the repository instead of PyPI:

```sh
uv tool install "ballastd[links] @ git+https://github.com/PatrickBamber/ballastd@v0.7.0"
```

To use it with your own programs, go to [Install on your machine](#install-on-your-machine).

## The problem

A chat model, an image model and a speech service each fit on their own. Start them
together and the machine runs out of memory: a crash, a killed process, or everything
swapping. Coding agents make this worse, because they start things without knowing what
already runs.

ballastd keeps the books. You say how much memory each program needs. Before anything
starts, it checks that the memory is there. If it is not, it can stop something with the
same or a lower priority first, and it counts that memory as free only after it has checked
that it really is free.

The daemon is `ballastd`, the command is `ballast`.

## How it admits work

```mermaid
flowchart TD
    ask["You or an agent asks for a workload"] --> measure["Measure free memory in each pool"]
    measure --> fits{"Fits above the safety floor?"}
    fits -->|Yes| lease["Reserve the memory and grant a lease"]
    lease --> start["Start the workload"]
    fits -->|No| plan{"Would stopping evictable workloads of equal or lower priority make room?"}
    plan -->|Yes| stop["Stop them"]
    stop --> check["Check that the memory is really free"]
    check --> lease
    plan -->|No| refuse["Refuse, or wait if asked to"]
```

If ballastd cannot verify that the memory is free, the request fails and the memory stays counted
as used. [Architecture and scheduling](https://github.com/PatrickBamber/ballastd/blob/main/docs/explanation/architecture-and-scheduling.md)
explains each step.

## Features

| Feature | What it does |
| --- | --- |
| Memory pools | Knows unified memory (Apple Silicon, DGX Spark) and separate VRAM and RAM (graphics cards) |
| Leases | A program or agent holds a workload for as long as it needs it |
| Eviction | Makes room by stopping workloads of equal or lower priority, never `evictable = false` ones |
| Reservations | `ballast reserve 12GiB -- ./render.sh` holds memory for work ballastd did not start |
| Dry run | `ballast plan NAME` says what would happen, and changes nothing |
| Room for workers | `ballast headroom` says how many more parallel workers fit in memory now. Advice only; CPU load and VRAM are not counted |
| Optimise | Offers to stop vLLM workloads that nobody uses, or does it itself if you turn that on. Names a KV cache that is too big |
| Memory guard | `ballast-guard -- pytest -n auto` waits for memory and caps the workers. Work started without it is only lowered in priority unless you allow [more](https://github.com/PatrickBamber/ballastd/blob/main/docs/how-to/guard-heavy-work.md) |
| Dashboard | Web page served by the daemon at `/ui` |
| Linked machines | One dashboard for several computers, directly and encrypted, without an account |
| Tray icon | Health and controls next to the clock |
| Agents | An MCP server, and plugins for Claude Code and Codex |
| Service | Starts at login and comes back if it stops |

ballastd does not run models itself. It starts your own programs (or Docker containers on
Linux), watches them and stops them. It does not download models.

## Install on your machine

Linux and macOS (on Windows, use the PowerShell lines in the setup guide):

```sh
config="$HOME/.config/ballastd/ballastd.toml"
ballast init --detect -o "$config"   # reads your hardware, writes a configuration
ballast doctor --config "$config"    # read-only health checks
ballast service install --create-tokens   # start now and at every login; makes private tokens
ballast status
```

Then add your programs to `ballastd.toml`, each with the most memory it needs:

```toml
[[workloads]]
name = "my-model"
charges = { host = "8GiB" }
[workloads.launch]
argv = ["/usr/bin/my-server", "--port", "8080"]
```

```sh
ballast plan my-model                  # what would happen
ballast run my-model -- ./my-script    # keep it running while the script runs
```

`ballast bench` measures what ballastd costs on your machine, and `ballast tune` proposes more careful settings from that
([details](https://github.com/PatrickBamber/ballastd/blob/main/docs/REFERENCE.md#benchmark-and-tuning)).

**[The setup guide](https://github.com/PatrickBamber/ballastd/blob/main/docs/SETUP.md)**
goes step by step for Windows (AMD or NVIDIA), Mac, DGX Spark and other Linux.

By default only this computer can reach the daemon.

## Platforms

| Platform | Status | Limits |
| --- | --- | --- |
| Linux, NVIDIA DGX Spark (GB10, unified memory) | Verified on hardware | GPU memory is read per process from NVIDIA's tools |
| Linux, NVIDIA graphics card | Supported, tested in CI only | Not verified on hardware |
| Linux, AMD graphics card | Tested with synthetic fixtures only | **No real AMD hardware yet** |
| macOS, Apple Silicon | Verified on an M2 Pro; tested on macOS in CI | No Docker workloads or `calibrate`. Metal memory outside resident memory stays charged |
| Windows 11, AMD card | Daemon and GPU verified on a Radeon RX 9070 XT | Workloads end when the daemon stops. No Docker workloads. Not the Microsoft Store's Python |
| Windows 11, NVIDIA card | Tested on an RTX 3080 Laptop GPU. The fixes in 0.6.4 (#37) for free VRAM that read high and for the missing check of the Windows commit limit worked there: free VRAM closely matched `nvidia-smi`, idle and with test allocations, and work was refused when the configured commit safety floor left too little room. In a build after 0.6.4, reservations were gone within 0.22 s in 12 of 12 scripted disconnects of `ballast mcp` | Free VRAM with a real CUDA model loaded is not verified yet. CI covers NVIDIA-specific readings with simulated data |
| Windows, Intel card | Simulated calls in CI | Hardware verification pending |

Linux needs cgroup v2. `ballast service` for Windows is a Task Scheduler task. Its start, stop and
return after a crash were verified on Windows 11; a restart of the PC was not. Details are in the
[reference](https://github.com/PatrickBamber/ballastd/blob/main/docs/REFERENCE.md) and the
[roadmap](https://github.com/PatrickBamber/ballastd/blob/main/docs/ROADMAP.md).

## Measurements on two machines

These runs measured specific workloads. The latency figures use different percentiles,
so compare each machine with its own baseline.

- **MacBook Pro (M2 Pro, 16 GiB unified memory).** With `bcoord`, throughput rose
  45.1% and p95 latency fell 32.9%. With `wait_s` enabled, all 288 MCP calls
  completed without errors.
- **NVIDIA DGX Spark (Linux ARM64, GB10 unified memory).** Four synthetic 1 GiB jobs
  shared four CPU cores with a foreground probe. With `bcoord` placing jobs in systemd
  scopes and setting foreground and batch `CPUWeight` to 300 and 35, median probe
  latency fell from 13.57 to 4.48 ms, about a third of the baseline. Memory admission
  raised minimum `MemAvailable` by 1.75 GiB at a cost of about 10% in throughput.
  All 105 MCP calls completed without errors.

## Dashboard

Open `http://127.0.0.1:7433/ui`. It shows what is free in each pool, what runs, who holds
it, and what each model server reports. You can start, stop, reserve, optimise and drain
there. Anything that stops a workload asks first. The page loads nothing from other hosts.

![The introduction in the dashboard: a budget for your memory](https://raw.githubusercontent.com/PatrickBamber/ballastd/main/docs/images/introduction.png)

A new browser starts with this short introduction. **Settings > Show the introduction** opens
it again.

![The dashboard on a phone](https://raw.githubusercontent.com/PatrickBamber/ballastd/main/docs/images/phone.png)

If you use tokens, the tray can sign your browser in: the page and the tray show the same
six-digit number, and nothing secret goes into the address.
[More on the dashboard](https://github.com/PatrickBamber/ballastd/blob/main/docs/REFERENCE.md#web-gui).

## Several machines

![A map of three linked machines, with suggestions above it](https://raw.githubusercontent.com/PatrickBamber/ballastd/main/docs/images/machines.png)

One dashboard can show your other computers: an overview, and a tab for each one. Every
computer keeps its own daemon, which alone decides what runs there. It needs the `links`
extra on both.

1. On the computer to be seen: **Settings > Machines > Share this machine**. Copy the
   invitation.
2. On the computer with the dashboard: **Settings > Machines > Add a machine**. Paste it.
3. Compare the key, and approve it on the first computer, for viewing or full control.

The computers talk directly over mutually authenticated TLS. A Tailscale address also
works away from home. No ballastd token goes to another machine. Nothing is moved or
placed automatically: when you start a workload that exists on several machines, the
dashboard recommends one and you choose.

[Setup, Tailscale, command line and troubleshooting](https://github.com/PatrickBamber/ballastd/blob/main/docs/SETUP.md#8-link-your-machines).

## Idle workloads

`ballast optimise` (or **Optimise** in the dashboard) shows which workloads nobody uses and
what stopping them would free. It stops them only after you agree. Only a vLLM server
reports enough to prove that nothing runs, so it needs `[workloads.metrics]`. Everything
else counts as "not known" and stays.

[Metrics setup and the rules](https://github.com/PatrickBamber/ballastd/blob/main/docs/REFERENCE.md#idle-workloads).

## Tray icon

`ballast tray` shows the daemon's health next to the clock: green is healthy (on macOS
white or black), amber means a pool is nearly full or could not be measured, red that the
daemon needs attention. Its menu lists headroom and workloads, opens the dashboard, answers
link requests, starts a stopped local daemon, and stops, evicts or drains after a
confirmation. `ballast tray shortcut install` puts it into the menu of programs, `ballast tray autostart enable` starts it at login.
[Install it](https://github.com/PatrickBamber/ballastd/blob/main/docs/SETUP.md#5-add-a-tray-icon).

## Agents and MCP

Start the daemon as above and check `ballast status`. Generate a local stdio entry:

```sh
ballast mcp config --client claude-code   # or codex, cursor, generic
```

Paste the output into your MCP client and restart it. The client launches `ballast mcp`,
which reads the local daemon address and token file. Regenerate older local entries
with a hard-coded `--url`. Ask the agent to call `get_status` to check the connection.

For a managed workload, call `plan_workload` before `acquire_lease` and finish with
`release_lease`. For an external job, use `reserve_memory` with `wait_s` up to 60 seconds
to wait for room, then `release_reservation` when the job ends.

Plugins with a matching skill are in
[docs/PLUGINS.md](https://github.com/PatrickBamber/ballastd/blob/main/docs/PLUGINS.md).

## Coordinate batch jobs with bcoord

On Linux, macOS and Windows, install the optional [ballastd-coord add-on](https://github.com/PatrickBamber/ballastd/tree/main/packages/coord)
from the root of a repository checkout. It has its own version.

```sh
uv tool install ./packages/coord
bcoord enable
bcoord status
bcoord run --mem 2G -- make -j4
```

Run the last command in a project with a Makefile. With `ballast` on your path and
the daemon running, `bcoord` reserves 2 GiB without evicting models. The reservation
doesn't cap memory use. Use `--class latency` for foreground work or `--class benchmark`
to wait for participating batch jobs to finish. Only jobs run through `bcoord` take part.

## Security in short

- The daemon listens on `127.0.0.1` only. Any other address is refused without tokens.
- Tokens have two scopes: `read` looks, `mutate` changes. They never appear in a service
  file or an MCP entry.
- Foreign web pages cannot change anything.
- Programs are started from an argument list, never through a shell.
- Linked machines use their own keys. You approve each one, and you can revoke it.
- The daemon speaks plain HTTP. Across a network, use a VPN or a TLS proxy. Never expose it
  to the internet.

Details and how to report a problem: [SECURITY.md](https://github.com/PatrickBamber/ballastd/blob/main/SECURITY.md).

## Documentation

| Document | For |
| --- | --- |
| [Documentation index (Diátaxis)](https://github.com/PatrickBamber/ballastd/blob/main/docs/INDEX.md) | Tutorials, how-to guides, reference, explanation, and ADRs for ballastd and bcoord |
| [Setup guide](https://github.com/PatrickBamber/ballastd/blob/main/docs/SETUP.md) | Installing, tokens, linking machines, running as a service |
| [Reference](https://github.com/PatrickBamber/ballastd/blob/main/docs/REFERENCE.md) | How memory is measured, platform notes, configuration, CLI and API |
| [Order waiting work](https://github.com/PatrickBamber/ballastd/blob/main/docs/QUEUE.md) | Who goes first when several requests wait |
| [Plugins](https://github.com/PatrickBamber/ballastd/blob/main/docs/PLUGINS.md) | Claude Code, Codex and ChatGPT |
| [Demo](https://github.com/PatrickBamber/ballastd/blob/main/docs/DEMO.md) | Trying and recording the tray and dashboard |
| [Verification](https://github.com/PatrickBamber/ballastd/blob/main/docs/verify-ballastd.md) | Checking behaviour end to end |
| [Scope](https://github.com/PatrickBamber/ballastd/blob/main/SCOPE.md) and [roadmap](https://github.com/PatrickBamber/ballastd/blob/main/docs/ROADMAP.md) | What it is not, and what comes next |
| [AGENTS.md](https://github.com/PatrickBamber/ballastd/blob/main/AGENTS.md), [llms.txt](https://github.com/PatrickBamber/ballastd/blob/main/llms.txt) | For coding agents |
| [Changelog](https://github.com/PatrickBamber/ballastd/blob/main/CHANGELOG.md), [contributing](https://github.com/PatrickBamber/ballastd/blob/main/CONTRIBUTING.md) | Changes and development |

## Licence

ballastd is licensed under [Apache-2.0](https://github.com/PatrickBamber/ballastd/blob/main/LICENSE).
Redistributors must keep [NOTICE](https://github.com/PatrickBamber/ballastd/blob/main/NOTICE).
