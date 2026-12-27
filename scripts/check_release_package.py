#!/usr/bin/env python3
"""Build the wheel and sdist, inspect both, and run ``ballast`` from the wheel alone.

Stdlib only; needs ``uv`` and ``git`` on ``PATH``. Nothing is ever uploaded. The
artifacts go to a temporary directory unless ``--out-dir`` keeps them.

1. ``uv build`` makes the sdist, then the wheel from that sdist.
2. The metadata of both is compared with ``pyproject.toml`` and the version in
   ``src/ballastd/__init__.py``, its only source.
3. Their contents must include every tracked package file, ``LICENSE``, ``NOTICE``, ``README.md``
   and ``py.typed``, no file that git does not track (an untracked local file may hold
   credentials), no development or secret files, and pass the hygiene scan.
4. The wheel is installed into a new virtual environment outside the checkout, where
   ``ballast --version`` and ``ballast mcp config`` must work.

``--dist DIR`` checks the artifacts in ``DIR`` instead of building any. ``--tag TAG`` only checks
that ``TAG`` names this version and that the README tells how to install it from PyPI.

Exits 0 if everything holds, 1 if a check fails, 2 on usage or tool errors.
"""

from __future__ import annotations

import argparse
import ast
import configparser
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from collections.abc import Mapping, Sequence
from email.message import Message
from email.parser import BytesParser
from pathlib import Path, PurePosixPath
from typing import Any

from check_hygiene import scan_text

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_ROOT = "src/ballastd/"
VERSION_FILE = f"{PACKAGE_ROOT}__init__.py"
MCP_CLIENTS = ("claude-code", "codex", "cursor", "generic")
SDIST_REQUIRED = (
    "LICENSE",
    "NOTICE",
    "README.md",
    "PKG-INFO",
    "pyproject.toml",
    "src/ballastd/py.typed",
)

_FORBIDDEN_DIRS = frozenset(
    {
        ".claude",
        ".codex",
        ".git",
        ".hypothesis",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        "__pycache__",
        "build",
        "dist",
        "htmlcov",
        "node_modules",
        "venv",
    }
)
_FORBIDDEN_NAMES = re.compile(
    r"\.env(\..+)?|.+\.env|\.DS_Store|\.coverage(\..+)?|\.netrc|\.npmrc|\.pypirc|uv\.lock"
    r"|id_(rsa|dsa|ecdsa|ed25519)(\..+)?|auth\.json|credentials(\..+)?|settings\.local\.json"
    r"|.+\.(pyc|pyo|pem|key|p12|pfx|db|db-wal|db-shm|sqlite3?|log|swp|orig|rej)"
)
PYPI_INSTALL = 'uv tool install "ballastd[links]"'
_INSTALL_TEXTS = ("README.md", "docs/SETUP.md", "llms.txt")
_NOT_ON_PYPI = re.compile(
    r"(\bnot|\bnothing|n[\'\u2019]t)\b[\s*_>]+(?:[\w*_]+[\s*_>]+){0,3}(?:on|from)[\s*_>]+PyPI",
    re.IGNORECASE,
)
_INSTALLS = re.compile(r"uv tool install \"ballastd(\[[a-z,]+\])?\"")
_MARKDOWN_LINK = re.compile(r"\]\(\s*<?([^)\s>]+)")


class ToolError(RuntimeError):
    """A command this script depends on is missing or failed."""


def run(argv: Sequence[str], *, cwd: Path, env: Mapping[str, str] | None = None) -> str:
    """Run ``argv`` without a shell and return its stdout."""
    executable = shutil.which(argv[0])
    if executable is None:
        raise ToolError(f"{argv[0]} not found on PATH")
    proc = subprocess.run(
        [executable, *argv[1:]], cwd=cwd, env=env, capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise ToolError(f"{' '.join(argv)} exited {proc.returncode}\n{detail}")
    return proc.stdout


def read_wheel(path: Path) -> dict[str, bytes]:
    """Every file in the wheel, by archive path."""
    with zipfile.ZipFile(path) as archive:
        return {i.filename: archive.read(i) for i in archive.infolist() if not i.is_dir()}


def read_sdist(path: Path) -> dict[str, bytes]:
    """Every file in the sdist, by path below its single top-level directory."""
    root = path.name.removesuffix(".tar.gz")
    files: dict[str, bytes] = {}
    with tarfile.open(path, "r:gz") as archive:
        for member in archive.getmembers():
            if member.isdir():
                continue
            top, _, rest = member.name.partition("/")
            handle = archive.extractfile(member) if member.isreg() else None
            if top != root or not rest or handle is None:
                raise ToolError(f"unexpected sdist member {member.name!r}")
            files[rest] = handle.read()
    return files


def read_project(root: Path) -> dict[str, Any]:
    """The ``[project]`` table with the version that ``VERSION_FILE`` assigns."""
    project: dict[str, Any] = tomllib.loads((root / "pyproject.toml").read_text("utf-8"))["project"]
    if "version" in project or project.get("dynamic") != ["version"]:
        raise ToolError(f"pyproject.toml must leave the version, and only that, to {VERSION_FILE}")
    versions = [
        ast.literal_eval(node.value)
        for node in ast.parse((root / VERSION_FILE).read_text("utf-8")).body
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "__version__"
    ]
    if len(versions) != 1:
        raise ToolError(f"expected one __version__ in {VERSION_FILE}, found {len(versions)}")
    return {**project, "version": versions[0]}


def check_metadata(raw: bytes, project: Mapping[str, Any], label: str) -> list[str]:
    """Compare core metadata with the ``[project]`` table and packaging rules."""
    meta: Message = BytesParser().parsebytes(raw)
    problems: list[str] = []
    single = {
        "Name": project["name"],
        "Version": project["version"],
        "Summary": project["description"],
        "License-Expression": project["license"],
        "Requires-Python": project["requires-python"],
        "Description-Content-Type": "text/markdown",
    }
    for field, expected in single.items():
        if meta.get(field) != expected:
            problems.append(f"{label}: {field} is {meta.get(field)!r}, expected {expected!r}")
    urls = [f"{name}, {url}" for name, url in project["urls"].items()]
    multiple = {
        "License-File": project["license-files"],
        "Classifier": project["classifiers"],
        "Project-URL": urls,
    }
    for field, values in multiple.items():
        if sorted(meta.get_all(field, [])) != sorted(values):
            problems.append(f"{label}: {field} entries differ from pyproject.toml")
    if sorted((meta.get("Keywords") or "").split(",")) != sorted(project["keywords"]):
        problems.append(f"{label}: Keywords differ from pyproject.toml")
    if any(c.startswith("License ::") for c in meta.get_all("Classifier", [])):
        problems.append(f"{label}: a License classifier conflicts with License-Expression")
    description = raw.decode("utf-8").partition("\n\n")[2]
    if not description.strip():
        problems.append(f"{label}: the long description is empty")
    for target in _MARKDOWN_LINK.findall(description):
        if not target.startswith(("https://", "#")):
            problems.append(f"{label}: README link {target!r} breaks outside the repository")
    return problems


def check_files(files: Mapping[str, bytes], label: str) -> list[str]:
    """Reject development, cache and secret files, and content the hygiene scan refuses."""
    problems: list[str] = []
    for name, data in sorted(files.items()):
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts:
            problems.append(f"{label}: unsafe path {name}")
        if _FORBIDDEN_DIRS.intersection(path.parts[:-1]) or _FORBIDDEN_NAMES.fullmatch(path.name):
            problems.append(f"{label}: development or secret file {name}")
        if b"\x00" not in data[:8192]:
            findings = scan_text(data.decode("utf-8", errors="replace"), name)
            problems.extend(f"{label}: {finding.format()}" for finding in findings)
    return problems


def check_wheel(
    files: Mapping[str, bytes], project: Mapping[str, Any], package_files: Sequence[str]
) -> list[str]:
    """Check the wheel's metadata, entry points, licence and exact package contents."""
    info = f"{project['name']}-{project['version']}.dist-info"
    problems = check_files(files, "wheel")
    if (metadata := files.get(f"{info}/METADATA")) is None:
        problems.append(f"wheel: {info}/METADATA is missing")
    else:
        problems += check_metadata(metadata, project, "wheel")
    for name in ("LICENSE", "NOTICE"):
        if not files.get(f"{info}/licenses/{name}"):
            problems.append(f"wheel: {name} is missing")
    if "ballastd/py.typed" not in files:
        problems.append("wheel: ballastd/py.typed is missing")
    packaged = {name for name in files if not name.startswith(f"{info}/")}
    problems += [f"wheel: {n} is missing" for n in sorted(set(package_files) - packaged)]
    problems += [f"wheel: unexpected file {n}" for n in sorted(packaged - set(package_files))]
    entry_points = configparser.ConfigParser()
    entry_points.read_string(files.get(f"{info}/entry_points.txt", b"").decode("utf-8"))
    scripts = dict(entry_points["console_scripts"]) if "console_scripts" in entry_points else {}
    if scripts != project["scripts"]:
        problems.append(f"wheel: console scripts are {scripts}")
    return problems


def check_sdist(
    files: Mapping[str, bytes], project: Mapping[str, Any], tracked_files: Sequence[str]
) -> list[str]:
    """Check the sdist's metadata, that it holds the whole package and only tracked files."""
    problems = check_files(files, "sdist")
    untracked = set(files) - set(tracked_files) - {"PKG-INFO"}
    problems += [f"sdist: {name} is not tracked by git" for name in sorted(untracked)]
    required = {*SDIST_REQUIRED, *(n for n in tracked_files if n.startswith(PACKAGE_ROOT))}
    problems += [f"sdist: {name} is missing" for name in sorted(required - set(files))]
    if "PKG-INFO" in files:
        problems += check_metadata(files["PKG-INFO"], project, "sdist")
    return problems


def check_install(wheel: Path, version: str, work: Path) -> list[str]:
    """Install ``wheel`` into a new environment and run its commands outside the checkout."""
    venv, home = work / "venv", work / "home"
    home.mkdir()
    dropped = ("PYTHON", "VIRTUAL_ENV", "BALLAST", "XDG_CONFIG_HOME")
    env = {k: v for k, v in os.environ.items() if not k.startswith(dropped)}
    run(["uv", "venv", "--quiet", "--python", sys.executable, str(venv)], cwd=work, env=env)
    bin_dir = venv / ("Scripts" if os.name == "nt" else "bin")
    python = str(bin_dir / ("python.exe" if os.name == "nt" else "python"))
    run(["uv", "pip", "install", "--quiet", "--python", python, str(wheel)], cwd=work, env=env)
    env["HOME"] = str(home)
    problems: list[str] = []
    location = run([python, "-c", "import ballastd; print(ballastd.__file__)"], cwd=home, env=env)
    if not Path(location.strip()).is_relative_to(venv):
        problems.append(f"install: ballastd was imported from {location.strip()}")
    extras = (
        "from importlib.util import find_spec as f; "
        "print(f('pystray') or f('PIL') or f('cryptography'))"
    )
    if run([python, "-c", extras], cwd=home, env=env).strip() != "None":
        problems.append("install: an optional extra is installed without being asked for")
    for command in ("ballast", "ballastd"):
        reported = run([str(bin_dir / command), "--version"], cwd=home, env=env).strip()
        print(f"  {command} --version: {reported}")
        if version not in reported.split():
            problems.append(f"install: {command} --version printed {reported!r}")
    ballast = str(bin_dir / "ballast")
    for client in MCP_CLIENTS:
        argv = [ballast, "mcp", "config", "--client", client, "--json"]
        content = json.loads(run(argv, cwd=home, env=env))["content"]
        parsed = tomllib.loads(content) if client == "codex" else json.loads(content)
        servers = parsed["mcp_servers" if client == "codex" else "mcpServers"]
        command = servers["ballastd"]["command"]
        print(f"  ballast mcp config --client {client}: ok")
        if not Path(command).is_relative_to(venv):
            problems.append(f"install: mcp config for {client} points at {command}")
    return problems


def git_tracked_names() -> list[str]:
    """Every tracked file, relative to the repository root."""
    return [name for name in run(["git", "ls-files", "-z"], cwd=REPO_ROOT).split("\0") if name]


def single_artifact(directory: Path, pattern: str) -> Path:
    found = sorted(directory.glob(pattern))
    if len(found) != 1:
        raise ToolError(f"expected one {pattern} in {directory}, found {len(found)}")
    return found[0]


def check_bytes(files: Mapping[str, bytes], root: Path, label: str) -> list[str]:
    """Every file that comes from the repository must be the one in it."""
    return [
        f"{label}: {name} differs from the repository"
        for name, data in sorted(files.items())
        if (root / name).is_file() and (root / name).read_bytes() != data
    ]


def check_tag(tag: str, version: str, texts: Mapping[str, str]) -> list[str]:
    """Check that a release for PyPI is tagged with its version and its texts name PyPI."""
    problems = []
    if tag != f"v{version}":
        problems.append(f"tag: {tag!r} is not 'v{version}'")
    if PYPI_INSTALL not in texts["README.md"]:
        problems.append(f"README.md: {PYPI_INSTALL} is missing")
    problems += [
        f"{name}: does not install it from PyPI"
        for name, text in texts.items()
        if not _INSTALLS.search(text)
    ]
    problems += [
        f"{name}: says that ballastd is not on PyPI"
        for name, text in texts.items()
        if _NOT_ON_PYPI.search(text)
    ]
    return problems


def check_release(out_dir: Path, work: Path, *, build: bool = True) -> list[str]:
    """Build into ``out_dir``, unless told not to, and run every check; returns the problems."""
    project = read_project(REPO_ROOT)
    tracked = git_tracked_names()
    package_files = [n.removeprefix("src/") for n in tracked if n.startswith(PACKAGE_ROOT)]
    if build:
        run(["uv", "build", "--out-dir", str(out_dir)], cwd=REPO_ROOT)
    prefix = f"{project['name']}-{project['version']}"
    wheel = single_artifact(out_dir, f"{prefix}-*.whl")
    sdist = single_artifact(out_dir, f"{prefix}.tar.gz")
    wheel_files, sdist_files = read_wheel(wheel), read_sdist(sdist)
    print(f"built {wheel.name} ({len(wheel_files)} files, {wheel.stat().st_size} bytes)")
    print(f"built {sdist.name} ({len(sdist_files)} files, {sdist.stat().st_size} bytes)")
    problems = check_wheel(wheel_files, project, package_files)
    problems += check_sdist(sdist_files, project, tracked)
    problems += check_bytes(wheel_files, REPO_ROOT / "src", "wheel")
    problems += check_bytes(sdist_files, REPO_ROOT, "sdist")
    others = {path.name for path in out_dir.iterdir()} - {wheel.name, sdist.name, ".gitignore"}
    problems += [f"{name}: neither the wheel nor the sdist" for name in sorted(others)]
    print("clean environment, wheel only:")
    return problems + check_install(wheel, project["version"], work)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build and verify the release artifacts. Never uploads."
    )
    parser.add_argument("--out-dir", type=Path, help="keep the artifacts here (must be empty)")
    only = parser.add_mutually_exclusive_group()
    only.add_argument("--dist", type=Path, help="check the artifacts in here, build none")
    only.add_argument("--tag", help="only check that this tag is right for a release on PyPI")
    args = parser.parse_args(argv)
    if args.tag is not None:
        texts = {name: (REPO_ROOT / name).read_text("utf-8") for name in _INSTALL_TEXTS}
        return report(check_tag(args.tag, read_project(REPO_ROOT)["version"], texts))
    with tempfile.TemporaryDirectory(prefix="ballastd-release-") as scratch:
        work = Path(scratch).resolve()
        out_dir = work / "dist" if args.out_dir is None else args.out_dir.resolve()
        if args.dist is not None:
            out_dir = args.dist.resolve()
        elif out_dir.is_dir() and any(out_dir.iterdir()):
            print(f"release check error: {out_dir} is not empty", file=sys.stderr)
            return 2
        try:
            problems = check_release(out_dir, work, build=args.dist is None)
        except (OSError, ToolError, tarfile.TarError, zipfile.BadZipFile) as exc:
            print(f"release check error: {exc}", file=sys.stderr)
            return 2
    return report(problems)


def report(problems: Sequence[str]) -> int:
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print(f"release check failed: {len(problems)} problem(s)", file=sys.stderr)
        return 1
    print("release check ok; nothing uploaded")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
