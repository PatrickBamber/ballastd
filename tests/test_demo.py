"""``ballast demo``: made-up machines that are separate from anything real.

The daemon is a real ``ballast demo`` subprocess on a free loopback port, with its temporary
directory under ``tmp_path``.
"""

from __future__ import annotations

import getpass
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from itertools import pairwise
from pathlib import Path
from urllib.request import urlopen

import pytest

from ballastd.cli import EXIT_UNAVAILABLE
from ballastd.client import BallastClient, DaemonUnreachable
from ballastd.demo import DEMO_HOST, DEMO_PORT, INITIAL, ExampleModel, demo_config
from ballastd.metrics import tokens_since
from ballastd.tray.model import Health
from ballastd.tray.session import connect

ROOT = Path(__file__).resolve().parent.parent
BOGUS = "bogus-value-" + "z" * 20
posix_only = pytest.mark.skipif(os.name != "posix", reason="signals are POSIX-only")


def test_the_demo_configuration_is_made_up_and_stays_in_its_directory(tmp_path: Path) -> None:
    config = demo_config(tmp_path)
    assert config.daemon.driver == "fake"
    assert Path(config.state_dir).is_relative_to(tmp_path)
    assert Path(config.state_dir) != tmp_path
    names = {spec.name for spec in config.workloads}
    assert {name for name, _ in INITIAL} < names
    assert {"flux-schnell", "qwen3-32b"} <= names
    assert (DEMO_HOST, DEMO_PORT) == ("127.0.0.1", 17433)


def test_every_demo_workload_says_what_it_is(tmp_path: Path) -> None:
    assert all(spec.description for spec in demo_config(tmp_path).workloads)


def test_the_example_model_answers_at_a_plausible_speed(tmp_path: Path) -> None:
    now = 0.0
    model = ExampleModel(lambda: now)
    (source,) = [w.metrics for w in demo_config(tmp_path).workloads if w.metrics]
    readings = []
    for now in range(0, 60, 5):  # noqa: B007
        readings.append(model.read(source, 1))
    speeds = [tokens_since(a, b, "generated") for a, b in pairwise(readings)]
    assert all(s is not None and 30 * 5 < s < 55 * 5 for s in speeds)
    assert len(set(speeds)) > 3


@pytest.mark.skipif(not (ROOT / "docs" / "DEMO.md").is_file(), reason="docs/DEMO.md not written")
def test_the_documentation_names_the_demo_workloads(tmp_path: Path) -> None:
    text = (ROOT / "docs" / "DEMO.md").read_text("utf-8")
    missing = [w.name for w in demo_config(tmp_path).workloads if w.name not in text]
    assert missing == []


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _default_interrupt() -> None:
    signal.signal(signal.SIGINT, signal.SIG_DFL)


def start(tmp_path: Path, port: int) -> subprocess.Popen[str]:
    env = {
        **os.environ,
        "TMPDIR": str(tmp_path),
        "PYTHONUNBUFFERED": "1",
        "BALLAST_URL": f"http://{BOGUS}.invalid:1",
        "BALLAST_TOKEN": BOGUS,
        "BALLASTD_TOKEN": BOGUS,
        "BALLASTD_READ_TOKEN": BOGUS,
        "BALLASTD_MUTATE_TOKEN": BOGUS,
        "BALLASTD_CONFIG": str(tmp_path / BOGUS),
    }
    return subprocess.Popen(  # noqa: S603
        [sys.executable, "-m", "ballastd", "demo", "--port", str(port)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        preexec_fn=_default_interrupt if os.name == "posix" else None,  # noqa: PLW1509
    )


def wait_for(condition: Callable[[], bool], process: subprocess.Popen[str]) -> None:
    deadline = time.monotonic() + 30
    while True:
        with suppress(DaemonUnreachable):
            if condition():
                return
        assert process.poll() is None, process.communicate()
        assert time.monotonic() < deadline
        time.sleep(0.05)


@pytest.fixture
def running(tmp_path: Path) -> Iterator[tuple[str, subprocess.Popen[str]]]:
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    process = start(tmp_path, port)
    try:
        client = BallastClient(url, timeout=10)
        wait_for(lambda: len(client.call("GET", "/status")["leases"]) == len(INITIAL), process)
        yield url, process
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=10)


def private_words(tmp_path: Path) -> list[str]:
    words = [str(tmp_path), str(Path.home()), getpass.getuser(), socket.gethostname()]
    return [word for word in words if len(word) > 2]


def end(
    tmp_path: Path,
    running: tuple[str, subprocess.Popen[str]],
    ending: signal.Signals,
    seen: str = "",
) -> None:
    """Stop the demo; neither its output nor what was ``seen`` of it may show anything private."""
    url, process = running
    process.send_signal(ending)
    out, err = process.communicate(timeout=30)
    assert f"{url}/ui" in out
    assert f"ballast tray --url {url}" in out
    seen += out + err
    assert [word for word in private_words(tmp_path) if word in seen] == []
    assert BOGUS not in seen
    assert "Traceback" not in err
    assert list(tmp_path.glob("ballastd-demo-*")) == []


@posix_only
@pytest.mark.parametrize("ending", [signal.SIGINT, signal.SIGTERM], ids=["int", "term"])
def test_a_signal_ends_a_demo_and_leaves_nothing_behind(
    tmp_path: Path, running: tuple[str, subprocess.Popen[str]], ending: signal.Signals
) -> None:
    assert list(tmp_path.glob("ballastd-demo-*/state"))
    end(tmp_path, running, ending)
    assert running[1].returncode == 0


@posix_only
def test_a_demo_runs_and_leaves_nothing_behind(
    tmp_path: Path, running: tuple[str, subprocess.Popen[str]]
) -> None:
    url, process = running
    assert list(tmp_path.glob("ballastd-demo-*/state"))
    client = BallastClient(url, timeout=10)
    session = connect(url=url, uds=None, token=None, timeout=10, warn=lambda _: None)
    snapshot = session.snapshot()
    assert snapshot.health is Health.HEALTHY, snapshot.summary
    assert snapshot.status is not None
    assert snapshot.status.display_name == "Demo machine"
    assert "ballastd on Demo machine (88 GiB total)" in snapshot.summary
    held = {(w.spec_name, w.owner) for w in snapshot.status.workloads}
    assert held == set(INITIAL)

    environments = client.call("GET", "/environments")["environments"]
    assert [m["name"] for m in environments] == [
        "Demo machine",
        "Studio workstation",
        "Travel laptop",
    ]
    assert [m["direction"] for m in environments] == ["self", "both", "both"]
    assert {m["state"] for m in environments} == {"online"}
    for member in environments[1:]:
        there = client.call("GET", f"/environments/{member['fingerprint']}/status")
        assert there["workloads"], there
        assert there["display_name"] == member["name"]

    (pool,) = [p for p in client.call("GET", "/status")["pools"] if p["pool"] == "vram"]
    assert pool["workload_used_bytes"] > 0
    warned = client.call("POST", "/plan", {"workload": "gemma-3-12b"})["startup_warning"]
    assert "--gpu-memory-utilization" in warned

    def advised() -> bool:
        advice = client.call("POST", "/optimise/plan", {})["advice"]
        return "kv_cache" in {a["kind"] for a in advice}

    wait_for(advised, process)

    assert client.call("POST", "/plan", {"workload": "qwen3-32b"})["victims"]
    client.call("POST", "/leases", {"workload": "flux-schnell", "owner": "artist"})
    assert session.snapshot().health is Health.LOW
    assert client.call("POST", "/plan", {"workload": "qwen3-32b"})["victims"]

    def speed() -> float | None:
        (llama,) = client.call("GET", "/activity")["workloads"]
        assert llama["workload_id"].startswith("llama-3.1-8b")
        found: float | None = llama["generated_tokens_per_s"]
        return found

    wait_for(lambda: (speed() or 0) > 0, process)

    seen = ""
    for path in ("/status", "/profiles", "/ready", "/ui", "/environments", "/fleet/suggestions"):
        with urlopen(url + path, timeout=10) as reply:  # noqa: S310
            seen += reply.read().decode()
    end(tmp_path, running, signal.SIGINT, seen)


def test_a_taken_port_is_refused_without_a_traceback(tmp_path: Path) -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        process = start(tmp_path, taken.getsockname()[1])
        out, err = process.communicate(timeout=30)
    assert process.returncode == EXIT_UNAVAILABLE, err
    assert "bind_failed" in err
    assert "Traceback" not in out + err
    assert "Demo running" not in out
    assert list(tmp_path.glob("ballastd-demo-*")) == []
