"""``ballast demo``: a made-up machine to try, show or record the tray and the web GUI.

It runs a daemon with the ``fake`` driver, which starts no program and measures nothing, on
loopback, with a state directory of its own that is deleted at the end. It reads neither the
user's configuration nor any token, so it cannot reach the real daemon or its workloads.
"""

from __future__ import annotations

import tomllib
from importlib.resources import files
from pathlib import Path

from ballastd.client import BallastClient
from ballastd.config import DaemonConfig

__all__ = ["DEMO_HOST", "DEMO_PORT", "INITIAL", "demo_config", "load_initial"]

DEMO_HOST = "127.0.0.1"
DEMO_PORT = 17433
INITIAL = (
    ("llama-3.1-8b", "coding-agent"),
    ("whisper-large-v3", "voice-assistant"),
    ("document-index", "search-service"),
)
"""The workloads that run from the start, and who holds each."""


def demo_config(directory: Path) -> DaemonConfig:
    data = tomllib.loads(files("ballastd").joinpath("demo.toml").read_text("utf-8"))
    return DaemonConfig.model_validate({**data, "state_dir": str(directory / data["state_dir"])})


def load_initial(url: str) -> None:
    client = BallastClient(url, timeout=30.0)
    for workload, owner in INITIAL:
        client.call("POST", "/leases", {"workload": workload, "owner": owner})
