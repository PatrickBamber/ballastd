# Contributing to ballastd

## How contributions work

- **Issues are welcome.** Use the [bug report or feature request form](https://github.com/PatrickBamber/ballastd/issues/new/choose),
  also linked in the dashboard under Settings > About ballastd. Leave out tokens, IP addresses and private paths.
- **Pull requests are by invitation only for now.** Please open an issue first; unsolicited pull requests may be closed without review.
- **Security reports go through private reporting,** never public issues. See [SECURITY.md](SECURITY.md).
- Workflows from outside contributors only run after maintainer approval, and CI runs only on GitHub-hosted runners.
- `main` is protected: changes land through checked commits with passing CI, and force pushes and deletion are blocked.

Contributions should keep the codebase small, strictly typed, and backed by
tests. See [SCOPE.md](SCOPE.md) for v0.6.0 boundaries and [AGENTS.md](AGENTS.md)
for invariants that must not be broken.

## Development setup

Requires Python 3.11+ on Linux.

```sh
python3 -m venv .venv
.venv/bin/pip install -e ".[dev,links,tray]"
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

Tests marked `hardware` read a real DGX Spark. They are left out unless you ask for them with
`pytest -m hardware`. On a Mac, `scripts/mac_smoke.sh` checks a real installation in a temporary directory.

For longer Hypothesis runs, set `HYPOTHESIS_PROFILE=ci`.

Tests must never touch host services: use the `fake` or `demo` drivers,
temporary directories, loopback addresses, and marker-tagged child processes.

## Verification & formal model

- End-to-end daemon verification runbook: [docs/verify-ballastd.md](docs/verify-ballastd.md)
- TLA+ ledger and recovery specification (requires Java 17): [formal/README.md](formal/README.md)

## Releases

[RELEASING.md](RELEASING.md) has the steps. Only the maintainer releases.

## Commit style

Use short Conventional Commit subjects matching existing history, e.g.:

- `feat(api): ...`
- `fix(orchestrator): ...`
- `chore(release): ...`
- `docs: ...`
- `formal: ...`
