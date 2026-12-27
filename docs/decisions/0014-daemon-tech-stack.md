# 0014: Core daemon tech stack

Status: accepted, December 2026.

## Context

`ballastd` is a single-host daemon that manages memory-heavy local AI workloads across Linux,
macOS, and Windows. It exposes a local HTTP API, a JSON-RPC 2.0 MCP server (stdio and
streamable HTTP), a CLI (`ballast`), and a built-in web dashboard (`/ui`), while talking to
OS primitives (cgroup v2, `/proc`, NVML, macOS `libproc`/`sysctl`, Windows Job Objects and
PDH). The stack needs to stay small enough for a single maintainer to audit, test across
platforms, and ship without a multi-toolchain release pipeline.

## Decision

| Layer | Choice | Code |
| --- | --- | --- |
| Language & runtime | Python 3.11+ (`hatchling` build backend, `tomllib` from stdlib) | `pyproject.toml` |
| HTTP server | FastAPI + Starlette + Uvicorn (telemetry disabled at app creation) | `src/ballastd/api/server.py` |
| Validation & schemas | Pydantic v2 (`StrictModel`, `extra="forbid"`, immutable `FrozenDict`) | `src/ballastd/strict.py` |
| CLI | Click (`ballast`, alias `ballastd`) | `src/ballastd/cli.py` |
| Durable state | SQLite WAL via stdlib `sqlite3`, fail-closed validation, forward-only migrations | `src/ballastd/store/sqlite.py` |
| Web dashboard | Static HTML, CSS, and vanilla ES modules read once at startup; zero build step | `src/ballastd/api/webui.py`, `src/ballastd/web/` |
| OS & GPU bindings | `ctypes` (`libnvml`, macOS `libproc`, Windows `kernel32`/`ntdll`) + stdlib subprocesses (argv-only, no shell) | `src/ballastd/probes/libnvml.py`, `src/ballastd/probes/macos_private.py`, `src/ballastd/win32.py` |
| Optional capabilities | Extras `ballastd[links]` (`cryptography`) and `ballastd[tray]` (`pystray`, `pillow`) | `pyproject.toml` |
| Testing & verification | `pytest`, `hypothesis`, `mypy --strict` (with `pydantic.mypy`), `ruff`, plus TLA+ / TLC | `pyproject.toml`, `formal/` |

Key boundaries:

- **One schema source of truth.** Every config table, HTTP request body, and MCP tool argument
  derives from `StrictModel`. Unknown fields are rejected (HTTP 422 or MCP `isError`), and
  OpenAPI / MCP `inputSchema` documents are generated from the same models so documentation
  and validation cannot drift apart.
- **No external database or broker.** SQLite in WAL mode with `synchronous=FULL` and
  `BEGIN IMMEDIATE` transactions gives atomic crash-recoverable state in one local file with
  zero extra daemons. Opening validates the header, `application_id`, exact schema,
  `quick_check`, `foreign_key_check`, and cross-table invariants before serving; any mismatch
  fails closed.
- **No frontend build chain.** The web UI has no Node.js toolchain, bundler, or third-party
  runtime packages. It uses the public HTTP API with no privileged endpoints, builds DOM nodes
  with `textContent` only, and loads no external URLs (other than repository links in the
  About panel).
- **Direct OS bindings without compiled wheels.** Using `ctypes` for NVML, `libproc`, and
  Win32 avoids per-platform C/Rust compilation and binary signing while keeping the package
  pure Python.

## Alternatives considered

- **Go or Rust single binary.** Would give lower resident memory and faster startup (as
  measured for the tray in [0001](0001-tray-stack.md)). Not chosen for the daemon because
  shipping signed binaries across Linux, macOS, and Windows (x86-64 and ARM64) adds signing
  infrastructure and a second toolchain alongside Python tooling. *Uncertainty:* unlike the
  tray comparison in [0001](0001-tray-stack.md), no formal head-to-head benchmark of the
  daemon itself in Rust or Go was recorded in this repository.
- **ORM or document store (SQLAlchemy, TinyDB, JSON state file).** An ORM adds abstraction
  over exact schema validation and `BEGIN IMMEDIATE` transaction boundaries; a flat JSON file
  lacks atomic multi-table constraints. SQLite via stdlib `sqlite3` requires no dependency
  and lets `StateStore.open` verify exact DDL and foreign keys.
- **Frontend framework (React, Vue, Svelte) with a bundler.** Adds a Node.js build step,
  lockfile maintenance, and supply-chain surface for a single-host operational dashboard.
  Vanilla ES modules keep the UI auditable in-repo and shippable directly inside the Python
  wheel.
- **Compiled GPU/OS extensions (`pynvml`, `pywin32`, `psutil`).** Pulling in platform-specific
  native wheels increases installation friction and dependency churn. Loading `libnvml`,
  `libproc`, and Win32 DLLs lazily via `ctypes` (with `nvidia-smi` fallback when `libnvml` is
  absent) keeps base dependencies minimal and lets unit tests inject fakes on any OS.

## Consequences

- **Small dependency footprint:** the core daemon requires only five runtime packages
  (`pydantic`, `fastapi`, `starlette`, `uvicorn`, `click`).
- **Python 3.11+ is required** on every host running `ballastd` or `ballast`. On Windows,
  the Microsoft Store Python shim is unsupported because of sandboxing and Job Object /
  console behaviour.
- **Pure-Python overhead is negligible for the control plane** (sweeps run every 2 seconds
  by default and blocking probe/driver calls run in worker threads via `asyncio.to_thread`),
  while keeping the codebase uniform across daemon, CLI, MCP server, and tray.
- **Frontend discipline is manual:** without a TypeScript compiler or framework, the web UI
  relies on `tests/test_webui.py` and strict conventions (`dom.js`, `textContent`, CSS custom
  properties) to prevent regressions.
- **Native APIs require careful ctypes wrappers and fakes:** Windows and macOS kernel calls
  are verified on CI via fakes (`tests/windows_fakes.py`) in addition to hardware runs where
  available.
