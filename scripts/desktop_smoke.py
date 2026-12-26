"""Install ``ballastd[links,tray]`` from a wheel into a new environment and use it.

    python scripts/desktop_smoke.py [--wheel FILE] [--first-run]

Without the extras the tray has to say what is missing. With them, the shortcut in the menu of
programs is made, started, started again and removed. Everything is in a temporary directory.

``--first-run`` also sets this computer up as the tray does, with the real service manager and
login entry of the user, and takes that away again. It changes the account it runs in, so it
runs only where ``CI`` is set and where nothing of ballastd is there yet.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WINDOWS = sys.platform == "win32"
MAC = sys.platform == "darwin"
FRESH = (
    "import os, sys; from ballastd.clientconf import user_config_dir; "
    "from ballastd.tray.setup import find_new; "
    "sys.exit(find_new(user_config_dir(), os.environ) is None)"
)
SETUP = (
    "import os, sys; from pathlib import Path; from ballastd.clientconf import user_config_dir; "
    "from ballastd.tray.setup import find_new; "
    "found = find_new(user_config_dir(), os.environ); "
    "sys.exit('not new') if found is None else print(found.start())"
)


class Failed(Exception):
    """A check that did not hold."""


def check(holds: object, what: str) -> None:
    if not holds:
        raise Failed(what)
    print(f"ok    {what}", flush=True)


def run(
    command: Sequence[str | Path], environ: Mapping[str, str], *, limit: float = 240
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [str(part) for part in command],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=dict(environ),
        timeout=limit,
        check=False,
    )


def must(command: Sequence[str | Path], environ: Mapping[str, str]) -> str:
    done = run(command, environ)
    if done.returncode != 0:
        raise Failed(f"{' '.join(map(str, command[1:]))}: {done.returncode}\n{done.stderr}")
    return done.stdout


def clean() -> dict[str, str]:
    return {name: value for name, value in os.environ.items() if not name.startswith("BALLAST")}


def isolated(home: Path) -> dict[str, str]:
    """Every folder of the user is below ``home``."""
    places = {
        "HOME": home,
        "USERPROFILE": home,
        "APPDATA": home / "roaming",
        "LOCALAPPDATA": home / "local",
        "XDG_CONFIG_HOME": home / "config",
        "XDG_DATA_HOME": home / "data",
    }
    return {**clean(), **{name: str(path) for name, path in places.items()}}


def wait_for(holds: Callable[[], bool], seconds: float = 45) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if holds():
            return True
        time.sleep(0.25)
    return False


def begin(location: Path, environ: Mapping[str, str]) -> int:
    """Start what the menu of programs would start. The process ID."""
    if WINDOWS:
        script = "(Start-Process -FilePath $env:SHORTCUT -PassThru).Id"
        shell = ["powershell", "-NoProfile", "-NonInteractive", "-Command", script]
        return int(must(shell, {**environ, "SHORTCUT": str(location)}))
    if MAC:
        command = [str(location / "Contents/MacOS/ballastd")]
    else:
        (line,) = [
            each.removeprefix("Exec=")
            for each in location.read_text("utf-8").splitlines()
            if each.startswith("Exec=")
        ]
        command = shlex.split(line)
    quiet = subprocess.DEVNULL
    return subprocess.Popen(  # noqa: S603
        command, env=dict(environ), stdin=quiet, stdout=quiet, stderr=quiet
    ).pid


def end(pid: int, environ: Mapping[str, str]) -> None:
    if WINDOWS:
        run(["taskkill", "/T", "/F", "/PID", str(pid)], environ)
    else:
        os.kill(pid, 9)


def with_backend(ballast: Path, home: Path, environ: dict[str, str]) -> dict[str, str]:
    """A new environment never sees the system's PyGObject. Without it no entry is made; what
    is made with it is then checked with a module that stands in for it."""
    environ = {**environ, "DISPLAY": "", "WAYLAND_DISPLAY": ""}
    for command in ("tray shortcut install", "tray autostart enable"):
        said = run([ballast, *command.split()], environ)
        check(
            said.returncode == 2 and "no tray support" in said.stderr,
            f"without the system packages `ballast {command}` says what the tray needs",
        )
    check(not [*home.rglob("*.desktop")], "and makes no entry")
    stand_in = home / "stand-in"
    stand_in.mkdir()
    (stand_in / "gi.py").write_text("def require_version(name, version): pass\n", "utf-8")
    return {**environ, "PYTHONPATH": str(stand_in)}


def shortcut(ballast: Path, home: Path) -> None:
    environ = isolated(home)
    home.mkdir()
    install: list[str | Path] = [ballast, "tray", "shortcut", "install", "--json"]
    if not (WINDOWS or MAC):
        environ = with_backend(ballast, home, environ)
    made = json.loads(must(install, environ))
    location = Path(made["location"])
    check(made["enabled"] and made["program_found"], "the shortcut starts a program that is there")
    check(location.is_relative_to(home), "it is in the folder of this user")
    if WINDOWS or MAC:
        lock = home / "config/ballastd/tray.lock"
        pid = begin(location, environ)
        try:
            check(wait_for(lock.exists), "the shortcut starts the tray")
            time.sleep(3)
            again = run([ballast, "tray"], environ)
            check(
                again.returncode == 0 and "running already" in again.stdout,
                "a second tray says that one is running, and ends",
            )
        finally:
            end(pid, environ)
    else:
        said = run([ballast, "tray"], environ)
        check(
            said.returncode == 2 and "no tray support" in said.stderr,
            "without a graphical session the tray says what it needs",
        )
    must([ballast, "tray", "shortcut", "remove"], environ)
    left = [path for path in home.rglob("ballastd.*") if path.is_file()]
    check(not left, "nothing of the shortcut is left")


def first_run(python: Path, ballast: Path) -> None:
    if not os.environ.get("CI"):
        raise Failed("--first-run changes this account: it runs only where CI is set")
    environ = clean()
    before = json.loads(must([ballast, "tray", "autostart", "status", "--json"], environ))
    if before["enabled"]:
        raise Failed("the tray starts at login here already")
    if run([python, "-P", "-c", FRESH], environ).returncode != 0:
        raise Failed("ballastd is set up here already")
    must([ballast, "tray", "autostart", "enable"], environ)
    on = json.loads(must([ballast, "tray", "autostart", "status", "--json"], environ))
    check(on["enabled"] and on["program_found"], "the tray would start at the next login")
    if MAC:
        entry = Path(on["location"]).read_bytes()
        check(b"--from-menu" in entry, "and would show why if it could not")
    must([ballast, "tray", "autostart", "disable"], environ)
    off = json.loads(must([ballast, "tray", "autostart", "status", "--json"], environ))
    check(not off["enabled"], "and no more after it was disabled")
    try:
        print(must([python, "-P", "-c", SETUP], environ).strip())
        status: list[str | Path] = [ballast, "status", "--json"]
        check(
            wait_for(lambda: run(status, environ).returncode == 0, 90),
            "the set-up of the tray leaves a running daemon that needs its token",
        )
        found = json.loads(must(status, environ))
        check(found["pools"], "it knows the memory of this computer")
    finally:
        done = run([ballast, "service", "uninstall"], environ)
        print(done.stdout + done.stderr)
    check(done.returncode == 0, "the service is gone")


def main() -> int:
    parser = argparse.ArgumentParser(description="Install the desktop part and use it.")
    parser.add_argument("--wheel", type=Path)
    parser.add_argument("--first-run", action="store_true")
    options = parser.parse_args()
    uv = shutil.which("uv")
    if uv is None:
        print("desktop_smoke: needs uv", file=sys.stderr)
        return 2
    work = Path(tempfile.mkdtemp(prefix="ballastd-desktop-"))
    try:
        wheel = options.wheel
        venv = work / "a folder/venv"
        with ThreadPoolExecutor() as pool:
            made = pool.submit(must, [uv, "venv", "--python", sys.executable, venv], clean())
            if wheel is None:
                must([uv, "build", "--wheel", "--out-dir", work / "dist", ROOT], clean())
                (wheel,) = (work / "dist").glob("*.whl")
            made.result()
        folder = venv / ("Scripts" if WINDOWS else "bin")
        suffix = ".exe" if WINDOWS else ""
        python, ballast = folder / f"python{suffix}", folder / f"ballast{suffix}"
        install: list[str | Path] = [uv, "pip", "install", "--python", python]
        must([*install, wheel.resolve()], clean())
        environ = isolated(work / "bare")
        commands = ("tray", "tray shortcut install", "tray autostart enable")
        with ThreadPoolExecutor() as pool:
            answers = pool.map(lambda text: run([ballast, *text.split()], environ), commands)
            for command, said in zip(commands, answers, strict=True):
                check(
                    said.returncode == 2 and "install `ballastd[tray]`" in said.stderr,
                    f"without the extra, `ballast {command}` says what to install",
                )
        must([*install, f"{wheel.resolve()}[links,tray]"], clean())
        shortcut(ballast, work / "home")
        if options.first_run:
            first_run(python, ballast)
    except (Failed, subprocess.TimeoutExpired) as exc:
        print(f"FAIL  {exc}", file=sys.stderr)
        return 1
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("the desktop part installs, starts and leaves nothing")
    return 0


if __name__ == "__main__":
    sys.exit(main())
