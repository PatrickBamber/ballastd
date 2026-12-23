"""``ballast demo``: a made-up machine to try, show or record the tray and the web GUI.

It runs a daemon with the ``fake`` driver, which starts no program and measures nothing, on
loopback, with a state directory of its own that is deleted at the end. It reads neither the
user's configuration nor any token, so it cannot reach the real daemon or its workloads.
"""

from __future__ import annotations

import math
import threading
import time
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path

from ballastd.client import BallastClient
from ballastd.config import DaemonConfig

__all__ = ["DEMO_HOST", "DEMO_PORT", "INITIAL", "demo_config", "example_metrics", "load_initial"]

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


def _figures(elapsed_s: float) -> str:
    """What vLLM would report after ``elapsed_s`` of answering at a speed that varies a little."""
    turn = 2 * math.pi / _WAVE_S
    generated = _TOKENS_PER_S * elapsed_s + _SWING / turn * (1 - math.cos(turn * elapsed_s))
    figures = {
        "vllm:generation_tokens_total": round(generated),
        "vllm:prompt_tokens_total": round(3 * generated),
        "vllm:num_requests_running": 1,
        "vllm:num_requests_waiting": 0,
        "vllm:kv_cache_usage_perc": round(0.3 + 0.1 * math.sin(turn * elapsed_s), 3),
    }
    return "".join(f'{name}{{model_name="demo"}} {value}\n' for name, value in figures.items())


def example_metrics() -> str:
    """Serve made-up figures on a free loopback port until the process ends, and return the
    address. They take the same way as those of a real server."""
    started = time.monotonic()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = _figures(time.monotonic() - started).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_: object) -> None:
            pass

    server = ThreadingHTTPServer((DEMO_HOST, 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://{DEMO_HOST}:{server.server_port}"


def demo_config(directory: Path, metrics_url: str | None = None) -> DaemonConfig:
    data = tomllib.loads(files("ballastd").joinpath("demo.toml").read_text("utf-8"))
    if metrics_url is not None:
        data["workloads"][0]["metrics"] = {"kind": "vllm", "url": metrics_url}
    return DaemonConfig.model_validate({**data, "state_dir": str(directory / data["state_dir"])})


def load_initial(url: str) -> None:
    client = BallastClient(url, timeout=30.0)
    for workload, owner in INITIAL:
        client.call("POST", "/leases", {"workload": workload, "owner": owner})
