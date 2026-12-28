#!/usr/bin/env python3
"""Rerunnable CLI harness for ballastd property-based and fuzz tests.

Runs targeted or full Hypothesis suites with deterministic seeding and bounded
example counts suitable for local reproduction and CI.
"""

from __future__ import annotations

import argparse
import os
from collections.abc import Sequence
from pathlib import Path

import pytest

TARGETS: dict[str, tuple[str, ...]] = {
    "config": ("tests/test_fuzz_config.py",),
    "cli": ("tests/test_fuzz_cli.py",),
    "mcp": ("tests/test_fuzz_mcp_ipc.py",),
    "scheduler": ("tests/test_ledger_properties.py",),
    "guard": (
        "tests/test_guard_invariants.py",
        "tests/test_guard_invariant_properties.py",
        "tests/test_guard_policy.py",
        "tests/test_guard_pressure.py",
    ),
}

ALL_TARGETS: tuple[str, ...] = tuple(path for paths in TARGETS.values() for path in paths)

PROFILES: tuple[str, ...] = ("default", "ci")


def build_pytest_args(
    *,
    target: str,
    seed: int | None,
    show_statistics: bool,
    extra_args: Sequence[str],
) -> list[str]:
    """Build the pytest argument vector for the chosen fuzz target."""
    paths = ALL_TARGETS if target == "all" else TARGETS[target]
    cmd = ["-q", *paths]
    if seed is not None:
        cmd.append(f"--hypothesis-seed={seed}")
    if show_statistics:
        cmd.append("--hypothesis-show-statistics")
    cmd.extend(extra_args)
    return cmd


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments and execute the selected Hypothesis test targets."""
    parser = argparse.ArgumentParser(
        description="Run ballastd property-based and fuzz test suites."
    )
    parser.add_argument(
        "--target",
        choices=("all", *TARGETS),
        default="all",
        help="Suite target to execute (default: all).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="Deterministic Hypothesis seed for reproducing runs.",
    )
    parser.add_argument(
        "--profile",
        choices=PROFILES,
        default="default",
        help="Hypothesis profile registered in tests/conftest.py (default: default).",
    )
    parser.add_argument(
        "--max-examples",
        type=int,
        default=None,
        help="Optional override for fuzz test example count via BALLASTD_FUZZ_EXAMPLES.",
    )
    parser.add_argument(
        "--show-statistics",
        action="store_true",
        help="Pass --hypothesis-show-statistics to pytest.",
    )
    parser.add_argument(
        "pytest_args",
        nargs=argparse.REMAINDER,
        help="Additional arguments forwarded to pytest after '--'.",
    )
    args = parser.parse_args(argv)
    if args.max_examples is not None and args.max_examples < 1:
        parser.error("--max-examples must be at least 1")

    extra = list(args.pytest_args)
    if extra and extra[0] == "--":
        extra = extra[1:]

    os.environ["HYPOTHESIS_PROFILE"] = args.profile
    if args.max_examples is not None:
        os.environ["BALLASTD_FUZZ_EXAMPLES"] = str(args.max_examples)

    repo_root = Path(__file__).resolve().parent.parent
    os.chdir(repo_root)
    pytest_args = build_pytest_args(
        target=args.target,
        seed=args.seed,
        show_statistics=args.show_statistics,
        extra_args=extra,
    )
    return int(pytest.main(pytest_args))


if __name__ == "__main__":
    raise SystemExit(main())
