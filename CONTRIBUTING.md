# Contributing to ballastd

Contributions should keep the codebase small, strictly typed, and backed by
tests. See [SCOPE.md](SCOPE.md) for v0.1.0 boundaries and [AGENTS.md](AGENTS.md)
for invariants that must not be broken.

## Development setup

Requires Python 3.11+ on Linux.

```sh
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

## Required checks

Every change must pass all gates with zero warnings:

```sh
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/mypy src tests
.venv/bin/pytest -q
python3 scripts/check_hygiene.py
```

For longer Hypothesis runs, set `HYPOTHESIS_PROFILE=ci`.

Tests must never touch host services: use the `fake` or `demo` drivers,
temporary directories, loopback addresses, and marker-tagged child processes.

## Verification & formal model

- End-to-end daemon verification runbook: [docs/verify-ballastd.md](docs/verify-ballastd.md)
- TLA+ ledger and recovery specification (requires Java 17): [formal/README.md](formal/README.md)

## Commit style

Use short Conventional Commit subjects matching existing history, e.g.:

- `feat(api): ...`
- `fix(orchestrator): ...`
- `chore(release): ...`
- `docs: ...`
- `formal: ...`
