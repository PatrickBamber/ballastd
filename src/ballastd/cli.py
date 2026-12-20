"""``ballast`` command-line interface.

Milestone 1 offers offline commands only (config and state-store checks); the
daemon-facing commands arrive with the HTTP API in Milestone 2.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import click
from pydantic import ValidationError

from ballastd import __version__
from ballastd.config import load_config
from ballastd.errors import StateStoreError
from ballastd.store import StateStore

__all__ = ["main"]

_EXIT_INVALID = 2


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, prog_name="ballast")
def main() -> None:
    """Coordinate memory-heavy local AI workloads."""


@main.group()
def config() -> None:
    """Configuration commands."""


@config.command("check")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def config_check(path: Path) -> None:
    """Strictly validate a ballastd TOML config file."""
    try:
        cfg = load_config(path)
    except tomllib.TOMLDecodeError as exc:
        click.echo(f"invalid TOML: {exc}", err=True)
        raise SystemExit(_EXIT_INVALID) from exc
    except ValidationError as exc:
        click.echo(f"invalid configuration:\n{exc}", err=True)
        raise SystemExit(_EXIT_INVALID) from exc
    kind = "unified" if cfg.topology.is_unified else "split"
    click.echo(
        f"ok: {len(cfg.topology.pools)} pool(s) ({kind}), "
        f"{len(cfg.topology.domains)} domain(s), {len(cfg.workloads)} workload(s)"
    )


@main.group()
def state() -> None:
    """State store commands."""


@state.command("check")
@click.argument("path", type=click.Path(dir_okay=False, path_type=Path))
def state_check(path: Path) -> None:
    """Validate a state store and report its schema version (fails closed)."""
    try:
        with StateStore.open(path) as store:
            click.echo(
                f"ok: schema version {store.schema_version}, journal {store.journal_mode}, "
                f"{len(store.list_workloads())} workload(s)"
            )
    except StateStoreError as exc:
        click.echo(f"{exc.code}: {exc}", err=True)
        raise SystemExit(_EXIT_INVALID) from exc
