#!/usr/bin/env python3
"""Upgrade a released ``ballastd`` to a built wheel, uninstall it and check that nothing is left.

Stdlib only; needs ``uv`` on ``PATH``. Everything happens in a temporary directory outside the
checkout, with a home folder of its own. No daemon or tray is started.

1. Name, version and console scripts are read from the wheel itself, never from its file name.
2. ``uv venv`` makes a new virtual environment.
3. The previous release is installed: the newest older stable one on PyPI, the one that
   ``--previous-version`` names, or the file that ``--previous-wheel`` names.
4. Its version must be older than the wheel's, and ``ballast`` and ``ballastd`` must answer
   ``--version`` and ``--help``.
5. It is upgraded to the wheel. The installed files must be the wheel's, byte for byte.
6. It is uninstalled. No script, module, package directory or metadata may stay.
7. The temporary directory is removed, also after a failure.

Exits 0 if everything holds, 1 if a check fails, 2 on usage or tool errors. An index that cannot
be reached is such an error, never a reason to skip a step.
"""

from __future__ import annotations

import argparse
import configparser
import json
import os
import re
import sys
import tempfile
import zipfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from email.parser import BytesParser
from pathlib import Path

from check_release_package import ToolError, read_wheel, run

DISTRIBUTION = "ballastd"
COMMANDS = ("ballast", "ballastd")
INDEX = "https://pypi.org/simple"
PREFIX = "ballastd-smoke-"
_VERSION = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:\.dev([0-9]+))?")
_PROBE = """
import importlib.metadata as metadata, importlib.util, json, sysconfig
spec = importlib.util.find_spec("ballastd")
found = {
    "found": spec is not None,
    "origin": None if spec is None else spec.origin,
    "version": None,
    "scripts": [],
    "scripts_dir": sysconfig.get_path("scripts"),
    "site_dirs": sorted({sysconfig.get_path("purelib"), sysconfig.get_path("platlib")}),
}
try:
    distribution = metadata.distribution("ballastd")
except metadata.PackageNotFoundError:
    pass
else:
    found["version"] = distribution.version
    found["scripts"] = [
        e.name for e in distribution.entry_points if e.group in ("console_scripts", "gui_scripts")
    ]
print(json.dumps(found))
"""


class SmokeError(RuntimeError):
    """The arguments or a wheel cannot be used."""


@dataclass(frozen=True)
class Wheel:
    """What a ``ballastd`` wheel says about itself."""

    path: Path
    version: str
    scripts: tuple[str, ...]
    files: Mapping[str, bytes]


@dataclass(frozen=True)
class Installed:
    """What the virtual environment's own Python sees of ``ballastd``."""

    found: bool
    origin: str | None
    version: str | None
    scripts: tuple[str, ...]
    scripts_dir: Path
    site_dirs: tuple[Path, ...]


@dataclass(frozen=True)
class Sandbox:
    """A virtual environment in a temporary directory and the environment for its commands."""

    work: Path
    venv: Path
    env: Mapping[str, str]

    def program(self, name: str) -> str:
        directory, suffix = ("Scripts", ".exe") if os.name == "nt" else ("bin", "")
        return str(self.venv / directory / f"{name}{suffix}")

    def run(self, argv: Sequence[str]) -> str:
        return run(argv, cwd=self.work, env=self.env)

    def pip(self, action: str, *arguments: str) -> None:
        python = self.program("python")
        self.run(["uv", "pip", action, "--no-config", "--python", python, *arguments])

    def installed(self) -> Installed:
        data = json.loads(self.run([self.program("python"), "-I", "-c", _PROBE]))
        return Installed(
            found=data["found"],
            origin=data["origin"],
            version=data["version"],
            scripts=tuple(data["scripts"]),
            scripts_dir=Path(data["scripts_dir"]),
            site_dirs=tuple(Path(d) for d in data["site_dirs"]),
        )


def parse_version(text: str) -> tuple[int, int, int, int, int]:
    """A sort key for ``X.Y.Z`` or ``X.Y.Z.devN``, a development release before its release."""
    match = _VERSION.fullmatch(text)
    if match is None:
        raise SmokeError(f"not a version of the form X.Y.Z or X.Y.Z.devN: {text!r}")
    major, minor, patch, dev = match.groups()
    final = (1, 0) if dev is None else (0, int(dev))
    return (int(major), int(minor), int(patch), *final)


def find_wheel(pattern: str) -> Path:
    """The one file that ``pattern``, a path or a glob, names."""
    path = Path(pattern)
    if path.is_file():
        return path.resolve()
    relative = str(path.relative_to(path.anchor)) if path.anchor else str(path)
    try:
        matches = Path(path.anchor or ".").glob(relative)
        found = sorted(match for match in matches if match.is_file())
    except (IndexError, ValueError, NotImplementedError) as exc:
        raise SmokeError(f"unusable pattern {pattern!r}: {exc}") from exc
    if len(found) != 1:
        raise SmokeError(f"expected one file for {pattern!r}, found {len(found)}")
    return found[0].resolve()


def wheel_info(path: Path) -> Wheel:
    """Read name, version and console scripts from the wheel's ``dist-info``."""
    files = read_wheel(path)
    metadata = [n for n in files if n.count("/") == 1 and n.endswith(".dist-info/METADATA")]
    if len(metadata) != 1:
        raise SmokeError(f"{path.name}: expected one *.dist-info/METADATA, found {len(metadata)}")
    message = BytesParser().parsebytes(files[metadata[0]])
    if message.get("Name") != DISTRIBUTION:
        raise SmokeError(f"{path.name}: Name is {message.get('Name')!r}, not {DISTRIBUTION!r}")
    version = str(message.get("Version"))
    parse_version(version)
    entry_points = configparser.ConfigParser(interpolation=None)
    name = metadata[0].removesuffix("METADATA") + "entry_points.txt"
    entry_points.read_string(files.get(name, b"").decode("utf-8"))
    scripts = tuple(entry_points["console_scripts"]) if "console_scripts" in entry_points else ()
    if missing := [command for command in COMMANDS if command not in scripts]:
        raise SmokeError(f"{path.name}: no console script {', '.join(missing)}")
    if f"{DISTRIBUTION}/__init__.py" not in files:
        raise SmokeError(f"{path.name}: {DISTRIBUTION}/__init__.py is missing")
    return Wheel(path, version, scripts, files)


def leftovers(scripts_dir: Path, site_dirs: Iterable[Path], scripts: Iterable[str]) -> list[str]:
    """Names in the environment that an uninstalled ``ballastd`` should not have left."""
    names = {script.lower() for script in scripts}
    names |= {f"{name}.exe" for name in names}
    found = [
        str(path)
        for path in scripts_dir.iterdir()
        if path.name.lower().startswith("ballast") or path.name.lower() in names
    ]
    for site in site_dirs:
        if site.is_dir():
            found += [str(p) for p in site.iterdir() if p.name.lower().startswith(DISTRIBUTION)]
    return sorted(set(found))


def clean_environment(environ: Mapping[str, str], home: Path) -> dict[str, str]:
    """``environ`` without what could steer Python, uv, pip or ballast, with ``home`` as home."""
    kept = {"UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR"}
    dropped = ("BALLAST", "PYTHON", "VIRTUAL_ENV", "UV_", "PIP_", "XDG_CONFIG_HOME")
    env = {
        name: value
        for name, value in environ.items()
        if name.upper() in kept or not name.upper().startswith(dropped)
    }
    return {**env, "HOME": str(home), "USERPROFILE": str(home)}


def check_commands(sandbox: Sandbox, version: str) -> list[str]:
    """Both commands must answer ``--version``, naming ``version``, and ``--help``."""
    problems = []
    for command in COMMANDS:
        for flag in ("--version", "--help"):
            try:
                output = sandbox.run([sandbox.program(command), flag]).strip()
            except (ToolError, UnicodeDecodeError) as exc:
                problems.append(f"{command} {flag} failed: {exc}")
                continue
            if not output:
                problems.append(f"{command} {flag} printed nothing")
            elif flag == "--version" and version not in output.split():
                problems.append(f"{command} --version printed {output!r}, expected {version}")
            else:
                shown = output if flag == "--version" else f"{len(output.splitlines())} lines"
                print(f"   {command} {flag}: {shown}")
    return problems


def check_present(sandbox: Sandbox, version: str | None) -> tuple[Installed, list[str]]:
    """Check what is installed: its version, where it is imported from, and its commands."""
    installed = sandbox.installed()
    print(f"   installed version: {installed.version}; imported from {installed.origin}")
    problems = []
    if installed.version is None:
        return installed, [f"{DISTRIBUTION} is not installed"]
    if version is not None and installed.version != version:
        problems.append(f"installed version is {installed.version}, expected {version}")
    origin = installed.origin
    if origin is None or not Path(origin).resolve().is_relative_to(sandbox.venv.resolve()):
        problems.append(f"{DISTRIBUTION} is imported from {origin}, not from the environment")
    return installed, problems + check_commands(sandbox, installed.version)


def check_bytes(installed: Installed, wheel: Wheel) -> list[str]:
    """Every file of the package must be installed as the wheel has it."""
    names = sorted(n for n in wheel.files if n.startswith(f"{DISTRIBUTION}/"))
    problems = []
    for name in names:
        copies = [site / name for site in installed.site_dirs if (site / name).is_file()]
        if not copies or copies[0].read_bytes() != wheel.files[name]:
            problems.append(f"installed {name} is not the one in {wheel.path.name}")
    print(f"   {len(names) - len(problems)} of {len(names)} package files equal the wheel's")
    return problems


def create_sandbox(work: Path) -> Sandbox:
    """A new virtual environment below ``work``."""
    home, venv = work / "home", work / "venv"
    home.mkdir()
    sandbox = Sandbox(work, venv, clean_environment(os.environ, home))
    sandbox.run(["uv", "venv", "--no-config", "--python", sys.executable, str(venv)])
    print(f"2. new virtual environment: {venv}")
    return sandbox


def smoke(
    work: Path,
    wheel: Wheel,
    previous_version: str | None,
    previous_wheel: Wheel | None,
    problems: list[str],
) -> str:
    """Install, upgrade and uninstall below ``work``; returns the previous version.

    Failed checks go into ``problems``; a phase that has any is the last one.
    """
    sandbox = create_sandbox(work)
    index = ("--default-index", INDEX)
    expected = previous_version
    if previous_wheel is not None:
        expected = previous_wheel.version
        requirement: tuple[str, ...] = (str(previous_wheel.path),)
    elif previous_version is not None:
        requirement = (f"{DISTRIBUTION}=={previous_version}",)
    else:
        requirement = ("--prerelease", "disallow", f"{DISTRIBUTION}<{wheel.version}")
    print(f"3. install the previous release: {requirement[-1]}")
    sandbox.pip("install", *index, "--refresh-package", DISTRIBUTION, *requirement)

    print("4. check the previous release")
    before, found = check_present(sandbox, expected)
    problems += found
    old = before.version
    if old is not None and parse_version(old) >= parse_version(wheel.version):
        problems.append(f"previous version {old} is not older than {wheel.version}")
    if problems or old is None:
        return old or ""

    print(f"5. upgrade to {wheel.path.name}")
    sandbox.pip("install", *index, "--upgrade-package", DISTRIBUTION, str(wheel.path))
    after, found = check_present(sandbox, wheel.version)
    problems += found + check_bytes(after, wheel)
    if problems:
        return old

    print(f"6. uninstall {DISTRIBUTION}")
    sandbox.pip("uninstall", DISTRIBUTION)
    gone = sandbox.installed()
    if gone.found:
        problems.append(f"{DISTRIBUTION} can still be imported from {gone.origin}")
    if gone.version is not None:
        problems.append(f"metadata of {DISTRIBUTION} {gone.version} is still there")
    scripts = {*wheel.scripts, *before.scripts, *after.scripts}
    left = leftovers(gone.scripts_dir, gone.site_dirs, scripts)
    problems += [f"left behind: {name}" for name in left]
    print(
        f"   importable: {gone.found}; metadata: {gone.version}; files left: {len(left)}; "
        f"looked for scripts: {', '.join(sorted(scripts))}"
    )
    return old


def check_newer(old: str, new: str) -> list[str]:
    if parse_version(old) >= parse_version(new):
        return [f"previous version {old} is not older than {new}"]
    return []


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Upgrade the previous ballastd to a wheel, then uninstall it."
    )
    parser.add_argument("--wheel", required=True, help="the wheel to check: a path or a glob")
    previous = parser.add_mutually_exclusive_group()
    previous.add_argument("--previous-version", help="upgrade from this release, X.Y.Z")
    previous.add_argument("--previous-wheel", help="upgrade from this wheel file")
    args = parser.parse_args(argv)
    problems: list[str] = []
    error: str | None = None
    scratch: Path | None = None
    old = new = ""
    try:
        wheel = wheel_info(find_wheel(args.wheel))
        new = wheel.version
        print(
            f"1. wheel: {wheel.path.name}: {DISTRIBUTION} {new}; "
            f"console scripts: {', '.join(wheel.scripts)}"
        )
        previous_wheel = None
        old = args.previous_version
        if args.previous_wheel is not None:
            previous_wheel = wheel_info(find_wheel(args.previous_wheel))
            old = previous_wheel.version
        if old is not None:
            problems += check_newer(old, new)
        if not problems:
            with tempfile.TemporaryDirectory(prefix=PREFIX) as name:
                scratch = Path(name).resolve()
                old = smoke(scratch, wheel, args.previous_version, previous_wheel, problems)
    except (
        OSError,
        SmokeError,
        ToolError,
        UnicodeDecodeError,
        configparser.Error,
        zipfile.BadZipFile,
    ) as exc:
        error = str(exc)
    if scratch is not None:
        if scratch.exists():
            problems.append(f"the temporary directory is still there: {scratch}")
        else:
            print(f"7. temporary directory removed: {scratch}")
    for problem in problems:
        print(problem, file=sys.stderr)
    if error is not None:
        print(f"upgrade and uninstall smoke error: {error}", file=sys.stderr)
        return 2
    if problems:
        print(f"upgrade and uninstall smoke failed: {len(problems)} problem(s)", file=sys.stderr)
        return 1
    print(f"upgrade and uninstall smoke ok: {old} -> {new}; nothing left")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
