# How to develop and verify ballastd and bcoord

This guide covers the local developer check suite for `ballastd` and `packages/coord`
(`bcoord`). For the full release and hardware verification runbook, see
[docs/verify-ballastd.md](../verify-ballastd.md).

## 1. Set up a virtual environment

From the repository root, create a virtual environment with dev dependencies:

```sh
uv venv .venv
uv pip install --python .venv -e ".[dev,links,tray]"
```

On Windows PowerShell, executables live in `.venv\Scripts\`; on Linux and macOS they live
in `.venv/bin/`.

## 2. Run the ballastd check suite

Run all four gates before committing:

```sh
# 1. Tests (includes unit, property, formal-doc consistency, and real-daemon E2E tests)
.venv/bin/pytest -q

# 2. Lint and formatting
.venv/bin/ruff check .
.venv/bin/ruff format --check .

# 3. Strict static type checking
.venv/bin/mypy src tests

# 4. OSS hygiene and benchmark summary checks
python3 scripts/check_hygiene.py
python3 scripts/check_benchmarks.py
```

On a DGX Spark (Linux ARM64 with GB10 hardware), hardware-marked tests can be run with:

```sh
.venv/bin/pytest -q -m hardware
```

## 3. Run the bcoord (`packages/coord`) check suite

`packages/coord` has zero runtime dependencies and its own test suite:

```sh
cd packages/coord
uv venv .venv
uv pip install --python .venv -e . pytest mypy
.venv/bin/pytest -q
.venv/bin/mypy
```

On POSIX systems, you can also run the isolated end-to-end smoke script:

```sh
scripts/smoke.sh
```

## 4. Check the formal TLA+ model

Whenever you modify ledger equations, workload lifecycle transitions, reservation attribution,
or recovery invariants, re-run TLC against `formal/BallastdLedger.tla` and all 18 broken
configs in `formal/broken/`. See [formal/README.md](../../formal/README.md) for the exact
reproducible command and SHA-256 checksum for `tla2tools.jar`.

`tests/test_formal_docs.py` automatically verifies that `orchestrator/engine.py`'s docstring
action table and `formal/README.md` match `formal/BallastdLedger.tla` and `formal/broken/`.

## 5. Check release packaging (without uploading)

Before tagging or preparing a release, verify that the wheel and sdist build cleanly and
install into an isolated virtual environment:

```sh
python3 scripts/check_release_package.py
```

On macOS, `scripts/mac_smoke.sh` verifies installation and basic CLI operation in a
temporary directory.
