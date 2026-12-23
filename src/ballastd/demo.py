"""``ballast demo``: a made-up machine to try, show or record the tray and the web GUI.

It runs a daemon with the ``fake`` driver, which starts no program and measures nothing, on
loopback, with a state directory of its own that is deleted at the end. It reads neither the
user's configuration nor any token, so it cannot reach the real daemon or its workloads.
"""

from __future__ import annotations

import math
import time
import tomllib
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path

from ballastd.client import BallastClient
from ballastd.config import DaemonConfig
from ballastd.metrics import GENERATED, PROMPTED, MetricsSource, VllmReading

__all__ = ["DEMO_HOST", "DEMO_PORT", "INITIAL", "ExampleModel", "demo_config", "load_initial"]

DEMO_HOST = "127.0.0.1"
DEMO_PORT = 17433
INITIAL = (
    ("llama-3.1-8b", "coding-agent"),
    ("whisper-large-v3", "voice-assistant"),
    ("document-index", "search-service"),
)
"""The workloads that run from the start, and who holds each."""


_TOKENS_PER_S = 42.0
_SWING = 9.0
_WAVE_S = 25.0


class ExampleModel:
    """Made-up figures of a model that answers at a speed that varies a little. Given to the
    demo's daemon in place of what reads a real server, so nothing is opened or asked."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._started = clock()

    def read(self, _source: MetricsSource, _timeout_s: float) -> VllmReading:
        elapsed = self._clock() - self._started
        turn = 2 * math.pi / _WAVE_S
        generated = round(_TOKENS_PER_S * elapsed + _SWING / turn * (1 - math.cos(turn * elapsed)))
        prompted = 3 * generated
        return VllmReading(
            generated_tokens=generated,
            prompt_tokens=prompted,
            running=1,
            waiting=0,
            kv_cache=0.3 + 0.1 * math.sin(turn * elapsed),
            counters=frozenset({(GENERATED, "", generated), (PROMPTED, "", prompted)}),
        )


def demo_config(directory: Path) -> DaemonConfig:
    data = tomllib.loads(files("ballastd").joinpath("demo.toml").read_text("utf-8"))
    return DaemonConfig.model_validate({**data, "state_dir": str(directory / data["state_dir"])})


def load_initial(url: str) -> None:
    client = BallastClient(url, timeout=30.0)
    for workload, owner in INITIAL:
        client.call("POST", "/leases", {"workload": workload, "owner": owner})
