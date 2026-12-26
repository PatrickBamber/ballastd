# Tutorial: Your first managed workload with ballastd

In this tutorial you will run an isolated `ballastd` daemon in `--fake` mode (no GPU or
model weights required), inspect memory headroom, dry-run a workload plan, acquire and
release a lease, and reserve memory for an external command.

Nothing in this tutorial touches an existing `ballastd` installation, port `7433`, or your
real hardware.

## Prerequisites

- Python 3.11 or later.
- `ballast` installed (for example via `uv tool install ballastd` or from a local checkout
  using `.venv/bin/ballast` on POSIX / `.venv\Scripts\ballast.exe` on Windows).

## 1. Create an isolated workspace and config

Create a temporary directory and a minimal `ballastd.toml` with one unified memory pool and
two example workloads:

```toml
# scratch-ballastd.toml
state_dir = "./state"

[daemon]
driver = "fake"

[api]
host = "127.0.0.1"
port = 17533

[topology]
[[topology.pools]]
id = "unified"
kind = "unified"
capacity_bytes = "16GiB"
floor_bytes = "2GiB"

[[topology.domains]]
id = "host"
kind = "host"
pool = "unified"

[[workloads]]
name = "chat"
charges = { host = "8GiB" }
[workloads.launch]
argv = ["chat-server"]

[[workloads]]
name = "embed"
charges = { host = "6GiB" }
[workloads.launch]
argv = ["embed-server"]

[policies.chat]
priority = 10

[policies.embed]
priority = 0
```

## 2. Start the daemon in `--fake` mode

In one terminal, start the daemon on the isolated port:

```sh
ballast serve --config scratch-ballastd.toml --fake --port 17533
```

`--fake` uses an in-memory host probe and fake process driver so you can exercise the real
HTTP API, SQLite WAL state store, admission ledger, eviction planner, and audit log safely.

## 3. Check pool headroom

In a second terminal, point every command at the isolated daemon with `--url`:

```sh
ballast status --url http://127.0.0.1:17533
```

You will see the `unified` pool with 16 GiB capacity, a 2 GiB safety floor, and 0 running
workloads.

## 4. Dry-run an admission plan

Before starting anything, ask `ballastd` what would happen:

```sh
ballast plan chat --url http://127.0.0.1:17533
```

`ballast plan` is read-only: it reports whether `chat` fits, what headroom remains, and
whether any running workload would be evicted.

## 5. Acquire and release a lease

Start `chat` and hold a standing lease on it:

```sh
ballast lease acquire chat --owner tutorial-user --url http://127.0.0.1:17533
```

Note the returned `lease_id`, then inspect active leases and pool headroom:

```sh
ballast lease list --url http://127.0.0.1:17533
ballast status --url http://127.0.0.1:17533
```

Because `chat` has priority `10` and `embed` has priority `0`, try planning `embed` while
`chat` is running:

```sh
ballast plan embed --url http://127.0.0.1:17533
```

Both fit (`8 GiB + 6 GiB = 14 GiB`, leaving the `2 GiB` floor intact). Now release `chat`'s
lease:

```sh
ballast lease release <LEASE_ID> --owner tutorial-user --url http://127.0.0.1:17533
```

`ballastd` stops the workload, verifies release, and credits the memory back.

## 6. Reserve memory for an external command

When a script or build step needs memory that `ballastd` does not launch, wrap it with
`ballast reserve`:

```sh
ballast reserve 4GiB --url http://127.0.0.1:17533 -- python -c "print('working with 4GiB reserved')"
```

`ballast reserve` holds 4 GiB for the duration of the command, renews the reservation while
the command runs, and releases it when the command exits.

## 7. Clean up

Press `Ctrl+C` in the first terminal to stop the isolated daemon, then delete the temporary
config and `./state` directory.

## Next steps

- Set up `ballastd` on your real hardware: [Setup guide](../SETUP.md).
- Learn how `ballastd` accounts for memory and verifies release:
  [Architecture and scheduling](../explanation/architecture-and-scheduling.md).
- Tune thresholds and ownership detection:
  [How to tune Advanced settings](../how-to/tune-advanced-settings.md).
