"""Cross-platform E2E verification harness for ballastd and bcoord.

Runs the end-to-end and adversarial verification suites natively on Windows or
Linux, and optionally inside an ephemeral Linux Docker container without
touching existing containers or shared host services.
"""

from __future__ import annotations

import argparse
import os
import platform
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_IMAGE = "python:3.12-slim-bookworm"


@dataclass(frozen=True, slots=True)
class SuiteResult:
    name: str
    returncode: int


def _venv_python() -> str:
    candidates = [
        ROOT / ".venv" / "Scripts" / "python.exe",
        ROOT / ".venv" / "bin" / "python",
    ]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)
    return sys.executable


def _run_step(name: str, argv: list[str], env: dict[str, str] | None = None) -> SuiteResult:
    print(f"\n=== [{name}] ===", flush=True)
    print(f"$ {' '.join(argv)}", flush=True)
    done = subprocess.run(argv, cwd=ROOT, env=env, check=False)
    print(f"=== [{name}] exit={done.returncode} ===", flush=True)
    return SuiteResult(name=name, returncode=done.returncode)


def run_native(full: bool) -> list[SuiteResult]:
    """Run the E2E suite natively on the current host."""
    python = _venv_python()
    results: list[SuiteResult] = []

    ballast_targets = ["tests/test_e2e_cross_platform.py", "tests/test_winloop.py"]
    if sys.platform.startswith("linux"):
        ballast_targets.append("tests/test_e2e_daemon.py")
    if full:
        ballast_targets = ["tests"]

    results.append(
        _run_step(
            f"native-{platform.system().lower()}-ballastd",
            [python, "-m", "pytest", "-ra", *ballast_targets],
        )
    )

    coord_targets = ["packages/coord/tests/test_e2e_cross_platform.py"]
    if full:
        coord_targets = ["packages/coord/tests"]

    results.append(
        _run_step(
            f"native-{platform.system().lower()}-bcoord",
            [python, "-m", "pytest", "-ra", *coord_targets],
        )
    )
    return results


def run_docker_cgroup(image: str) -> SuiteResult:
    """Run the cgroup process-tree test in a fresh container with a cgroup v2 of its own.

    That needs ``--privileged``. ``--cgroupns=private`` keeps the test inside the container's own
    part of the tree: its processes move into a leaf so that memory can be delegated.
    """
    script = (
        "set -eu; "
        "mkdir -p /tmp/work; "
        "cp -a /src/pyproject.toml /src/README.md /src/LICENSE /src/NOTICE "
        "/src/src /src/tests /src/scripts /tmp/work/; "
        "cd /tmp/work; "
        "mkdir /sys/fs/cgroup/harness; "
        "for pid in $(cat /sys/fs/cgroup/cgroup.procs); do "
        "echo $pid 2>/dev/null > /sys/fs/cgroup/harness/cgroup.procs "
        "|| test ! -e /proc/$pid; done; "
        "echo +memory > /sys/fs/cgroup/cgroup.subtree_control; "
        "python -m venv /tmp/venv; "
        "/tmp/venv/bin/pip install -q --no-cache-dir -e '.[dev]'; "
        "BALLASTD_E2E_NEEDS_CGROUP=1 /tmp/venv/bin/pytest -ra "
        "tests/test_e2e_cross_platform.py -k cgroup"
    )
    options = ["--privileged", "--cgroupns=private"]
    return _run_step(f"docker-linux-cgroup-{image}", _docker(image, script, options))


def _docker(image: str, script: str, options: list[str]) -> list[str]:
    name = f"ballastd-e2e-{uuid.uuid4().hex[:10]}"
    mount = f"{ROOT.resolve()}:/src:ro"
    return [
        "docker",
        "run",
        "--rm",
        "--name",
        name,
        *options,
        "-v",
        mount,
        image,
        "sh",
        "-c",
        script,
    ]


def run_docker(image: str, full: bool) -> list[SuiteResult]:
    """Run the Linux E2E suites inside fresh, self-removing Docker containers."""
    ballast_targets = (
        "tests" if full else "tests/test_e2e_cross_platform.py tests/test_e2e_daemon.py"
    )
    coord_targets = (
        "packages/coord/tests"
        if full
        else "packages/coord/tests/test_e2e_cross_platform.py packages/coord/tests/test_bcoord.py"
    )
    container_script = (
        "set -eu; "
        "mkdir -p /tmp/work; "
        "cp -a /src/pyproject.toml /src/README.md /src/LICENSE /src/NOTICE "
        "/src/AGENTS.md /src/CHANGELOG.md /src/CONTRIBUTING.md /src/RELEASING.md "
        "/src/SCOPE.md /src/SECURITY.md /src/llms.txt "
        "/src/src /src/tests /src/packages /src/scripts /src/docs /src/formal /src/plugins "
        "/tmp/work/; "
        "cd /tmp/work; "
        "if ! command -v ps >/dev/null 2>&1; then "
        "apt-get update -qq; apt-get install -y -qq procps >/dev/null; "
        "fi; "
        "python -m venv /tmp/venv; "
        "/tmp/venv/bin/pip install -q --no-cache-dir -e '.[dev]' -e packages/coord; "
        "export PATH=/tmp/venv/bin:$PATH; "
        f"rc1=0; /tmp/venv/bin/pytest -ra {ballast_targets} || rc1=$?; "
        f"rc2=0; /tmp/venv/bin/pytest -ra {coord_targets} || rc2=$?; "
        'echo "DOCKER_BALLASTD_RC=$rc1 DOCKER_BCOORD_RC=$rc2"; '
        "test $rc1 -eq 0 && test $rc2 -eq 0"
    )
    return [
        _run_step(f"docker-linux-{image}", _docker(image, container_script, [])),
        run_docker_cgroup(image),
    ]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run cross-platform ballastd and bcoord E2E verification suites."
    )
    parser.add_argument(
        "--mode",
        choices=("native", "docker", "cgroup", "all"),
        default="native",
        help="Native host, Linux Docker containers, only the cgroup test in one, or all.",
    )
    parser.add_argument(
        "--image",
        default=DEFAULT_IMAGE,
        help=f"Linux Docker image to use in docker/all mode (default: {DEFAULT_IMAGE}).",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="Run the full test suites instead of only the E2E suites.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    results: list[SuiteResult] = []
    if args.mode in ("native", "all"):
        results.extend(run_native(full=args.full))
    if args.mode in ("docker", "all"):
        results.extend(run_docker(image=args.image, full=args.full))

    if args.mode == "cgroup":
        results.append(run_docker_cgroup(args.image))

    print("\n=== E2E Summary ===", flush=True)
    failed = False
    for item in results:
        status = "PASS" if item.returncode == 0 else f"FAIL (rc={item.returncode})"
        print(f"  {item.name}: {status}", flush=True)
        if item.returncode != 0:
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
