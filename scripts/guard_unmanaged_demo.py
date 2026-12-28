#!/usr/bin/env python3
"""Show ``ballast-guard watch`` on real processes that nobody declared, and the wrapper alone.

Linux only. It touches nothing but its own children: the guard is told that only programs
with a name made up for this run are heavy work, everything else has no name to match. No
memory pressure is made; the warning threshold is set above what is available now. Each of
the six workers holds 20 MiB. There is no daemon: the address it asks has no listener.
"""

from __future__ import annotations

import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

LOAD = """\
import subprocess
import sys
import time

if "worker" in sys.argv:
    held = bytearray(b"x") * (20 * 2**20)
    while True:
        time.sleep(0.05)
workers = [
    subprocess.Popen([sys.executable, __file__, "worker"], start_new_session=own)
    for own in (False, False, True)
]
print(*(each.pid for each in workers), flush=True)
for each in workers:
    each.wait()
"""
SECRET = secrets.token_hex(16)


def state(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rpartition(")")[2].split()[0]
    except OSError:
        return "gone"


def policy(pid: int) -> str:
    return "batch" if os.sched_getscheduler(pid) == os.SCHED_BATCH else "other"


def until(what: str, found: Callable[[], bool], seconds: float = 20.0) -> None:
    end = time.monotonic() + seconds
    while not found():
        if time.monotonic() > end:
            raise SystemExit(f"FAILED: waited in vain until {what}")
        time.sleep(0.1)


class Tree:
    def __init__(self, label: str, script: Path) -> None:
        self.label = label
        self.controller = subprocess.Popen(
            [sys.executable, str(script), f"--api-key={SECRET}"],
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        output = self.controller.stdout
        line = output.readline() if output is not None else ""
        self.pids = [self.controller.pid, *map(int, line.split())]

    def states(self) -> list[str]:
        return [state(pid) for pid in self.pids]

    def paused(self) -> bool:
        return set(self.states()) == {"T"}

    def runs(self) -> bool:
        return "T" not in self.states()

    def show(self) -> None:
        sessions = len({os.getsid(pid) for pid in self.pids})
        print(
            f"  tree {self.label}: states {self.states()}, scheduling "
            f"{[policy(pid) for pid in self.pids]}, {sessions} sessions"
        )

    def end(self) -> None:
        for pid in reversed(self.pids):
            if state(pid) != "gone":
                os.kill(pid, signal.SIGKILL)
        self.controller.wait(timeout=10)


class Demo:
    def __init__(self, work: Path) -> None:
        self.work = work
        self.name = f"guarddemo{secrets.token_hex(4)}"
        self.script = work / f"{self.name}.py"
        self.script.write_text(LOAD, encoding="utf-8")
        self.guard_dir = work / "guard"
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("BALLAST", "PYTEST"))}
        self.env.update(
            BALLAST_URL=f"http://127.0.0.1:{port}",
            XDG_CONFIG_HOME=str(work / "config"),
            XDG_STATE_HOME=str(work / "state"),
            PYTHONUNBUFFERED="1",
        )

    def watch(self, action: str, *settings: str) -> subprocess.Popen[bytes]:
        values = [
            f"unmanaged_action={action}",
            "act_on=test_runner",
            f"test_runner_names={self.name}",
            "model_server_names=",
            "vm_names=",
            "node_names=",
            "compiler_names=",
            "min_tree_bytes=0",
            "interval_s=0.3",
            "action_gap_s=0.5",
            "warning_available_percent=90",
            "critical_available_percent=0",
            *settings,
        ]
        command = [sys.executable, "-m", "ballastd.guard", "watch"]
        command += ["--state-dir", str(self.guard_dir)]
        for each in values:
            command += ["--set", each]
        print(f"$ ballast-guard watch --state-dir <tmp> --set {' --set '.join(values[:2])} ...")
        return subprocess.Popen(
            command, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

    def log(self) -> list[dict[str, Any]]:
        path = self.guard_dir / "guard-log.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def unmanaged(self) -> None:
        older, newer = Tree("A (older)", self.script), Tree("B (newer)", self.script)
        guards: list[subprocess.Popen[bytes]] = []
        try:
            print("\n1. Default action: the undeclared trees are found and only lowered")
            guards.append(self.watch("deprioritise"))
            pids = [*older.pids, *newer.pids]
            until("both are lowered", lambda: {policy(pid) for pid in pids} == {"batch"})
            time.sleep(1.5)
            for tree in (older, newer):
                tree.show()
                if not tree.runs():
                    raise SystemExit("FAILED: something was paused by default")
            for each in self.log()[-1]["trees"]:
                print(
                    f"  log: {each['kind']}, {each['processes']} processes, "
                    f"{each['memory_bytes'] / 2**20:.0f} MiB as a tree"
                )
            guards[-1].send_signal(signal.SIGTERM)
            print(f"  SIGTERM to the guard: it ends with {guards[-1].wait(timeout=20)}")
            for tree in (older, newer):
                tree.show()
            if {policy(pid) for pid in pids} != {"other"}:
                raise SystemExit("FAILED: a priority was not restored")

            print("\n2. Pausing, chosen by the user: the newer tree stops, the older one goes on")
            guards.append(self.watch("pause"))
            until("the newer tree is paused", newer.paused)
            time.sleep(1.0)
            older.show()
            newer.show()
            if not older.runs():
                raise SystemExit("FAILED: the last running tree was paused")

            print("\n3. The guard is killed with SIGKILL: its watchdog resumes the tree")
            guards[-1].kill()
            guards[-1].wait(timeout=10)
            until("the tree runs again", newer.runs)
            until("the priority is back", lambda: {policy(pid) for pid in pids} == {"other"})
            newer.show()
            self.show_log()
        finally:
            for guard in guards:
                if guard.poll() is None:
                    guard.terminate()
                    guard.wait(timeout=20)
            for tree in (older, newer):
                tree.end()

    def show_log(self) -> None:
        print("\n4. The log")
        for entry in self.log():
            if entry["kind"] in ("start", "stop", "level", "decision"):
                parts = [entry["kind"], entry.get("level"), entry.get("event")]
                parts += [entry.get("tree_kind"), entry.get("reason")]
                print("  " + " | ".join(str(part) for part in parts if part))
        text = "".join(
            each.read_text(encoding="utf-8", errors="replace")
            for each in self.guard_dir.iterdir()
            if each.is_file()
        )
        print(f"  the key on the command line is in a file of the guard: {SECRET in text}")
        if SECRET in text:
            raise SystemExit("FAILED: a secret was written")

    def alone(self) -> None:
        print("\n5. Five test runs at once through the wrapper, without daemon and guard")
        project = self.work / "project"
        project.mkdir()
        test = "import time\n\n\ndef test_it():\n    time.sleep(1.5)\n"
        (project / "test_it.py").write_text(test, encoding="utf-8")
        (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        command = [sys.executable, "-m", "ballastd.guard", "--", sys.executable, "-m", "pytest"]
        command += ["-n", "8", "-q", "-p", "no:cacheprovider"]
        print("$ ballast-guard -- python -m pytest -n 8 -q   (five times)")
        config = self.work / "config" / "ballastd"
        config.mkdir(parents=True)
        (config / "ballastd.toml").write_text(
            "[guard]\nmax_workers = 2\nmax_workers_total = 4\nworker_bytes = 33554432\n"
            "warning_available_percent = 1.0\ncritical_available_percent = 0.0\n"
            "warning_swap_percent = 1000.0\ncritical_swap_percent = 1000.0\n"
            "warning_psi_percent = 100.0\ncritical_psi_percent = 100.0\n",
            encoding="utf-8",
        )
        runs = [
            subprocess.Popen(
                command,
                cwd=project,
                env=self.env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for _ in range(5)
        ]
        most = 0
        slots = self.work / "state" / "ballastd" / "guard-slots"
        while any(run.poll() is None for run in runs):
            most = max(most, len(list(slots.glob("slot-*.json"))))
            time.sleep(0.05)
        for number, run in enumerate(runs, 1):
            said = run.communicate()[1].replace(self.name, "").strip().replace("\n", "; ")
            print(f"  run {number}: exit {run.returncode}; {said}")
        print(f"  most at the same time: {most}")
        if most != 2 or any(run.returncode for run in runs):
            raise SystemExit("FAILED: the limit did not hold")


def main() -> int:
    if sys.platform != "linux":
        print("this demo reads /proc, so it needs Linux", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="guard-demo-") as work:
        demo = Demo(Path(work))
        demo.unmanaged()
        demo.alone()
    print("\nEvery expectation held")
    return 0


if __name__ == "__main__":
    sys.exit(main())
