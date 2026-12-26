"""``ballast demo``: made-up machines to try, show or record the tray and the web GUI.

It runs a daemon with the ``fake`` driver, which starts no program and measures nothing, on
loopback, with a state directory of its own that is deleted at the end. It reads neither the
user's configuration nor any token, so it cannot reach the real daemon or its workloads.

With the extra ``ballastd[links]`` it is linked to two more made-up machines. They live in the
same process and have no address but that of their link, on loopback.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import math
import socket
import time
import tomllib
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ballastd.api.runtime import FAKE_BOOT_ID, Components, ServerSettings
from ballastd.client import BallastClient
from ballastd.config import DaemonConfig, DriverKind
from ballastd.drivers.demo import SyntheticHost
from ballastd.drivers.fake import FakeDriver
from ballastd.launchfingerprint import LaunchFingerprint
from ballastd.lease import ProcessIdentity
from ballastd.link_store import Address
from ballastd.metrics import GENERATED, PROMPTED, MetricsSource, VllmReading
from ballastd.orchestrator.attribution import AttributedHold
from ballastd.orchestrator.sweep import MemorySplit, SweepReading
from ballastd.store.sqlite import CacheUse
from ballastd.topology import DomainKind, PoolKind
from ballastd.workload import WorkloadSpec

if TYPE_CHECKING:
    from fastapi import FastAPI

    from ballastd.links import Links

__all__ = [
    "DEMO_HOST",
    "DEMO_PORT",
    "INITIAL",
    "DemoHost",
    "ExampleModel",
    "Machine",
    "demo_app",
    "demo_components",
    "demo_config",
    "demo_machines",
    "load_initial",
]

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
_GIB = 2**30
_USED = 0.85
_SYSTEM = {PoolKind.VRAM: 0.02, PoolKind.RAM: 0.08, PoolKind.UNIFIED: 0.05}
_FILE_CACHE = 0.1
_CACHE_BYTES = 4 * _GIB
_CONVERSATION_BYTES = _GIB


def _cache_use(model: WorkloadSpec) -> CacheUse:
    """What the demo's model is said to have used of its KV cache in the last days."""
    return CacheUse(
        spec_name=model.name,
        launch=LaunchFingerprint.of(model.launch),
        reserved_bytes=_CACHE_BYTES,
        conversation_bytes=_CONVERSATION_BYTES,
        peak_bytes=_GIB * 4 // 5,
        watched_ns=60 * 3600 * 10**9,
        busy_readings=4000,
    )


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
            kv_cache=0.14 + 0.05 * math.sin(turn * elapsed),
            kv_cache_bytes=_CACHE_BYTES,
            conversation_bytes=_CONVERSATION_BYTES,
            block_bytes=16 * 2**20,
            counters=frozenset({(GENERATED, "", generated), (PROMPTED, "", prompted)}),
        )


class DemoHost(SyntheticHost):
    """Made-up measurements: a workload uses most of what it declared, and the system a little."""

    def __init__(self, config: DaemonConfig, alive: Callable[[ProcessIdentity], bool]) -> None:
        super().__init__(config.topology)
        self._charges = {spec.name: spec.charges for spec in config.workloads}
        self._running = alive

    def read(
        self,
        workloads: Mapping[str, ProcessIdentity | None],
        holds: Mapping[str, AttributedHold] | None = None,
    ) -> SweepReading:
        topology = self._topology
        available = {
            pool.id: pool.capacity_bytes - round(_SYSTEM[pool.kind] * pool.capacity_bytes)
            for pool in topology.pools
        }
        devices = {d.id for d in topology.domains if d.kind is DomainKind.DEVICE}
        usage: dict[str, dict[str, int]] = {}
        split: dict[str, MemorySplit] = {}
        for workload_id, process in workloads.items():
            usage[workload_id] = {}
            if process is None or not self._running(process):
                continue
            charges = self._charges[workload_id.rpartition("-")[0]]
            used = {domain: round(_USED * size) for domain, size in charges.items()}
            usage[workload_id] = used
            for domain, size in used.items():
                available[topology.pool_of(domain)] -= size
            split[workload_id] = MemorySplit(
                gpu_bytes=sum(size for domain, size in used.items() if domain in devices),
                host_bytes=sum(size for domain, size in used.items() if domain not in devices),
            )
        cache = {
            pool.id: round(_FILE_CACHE * available[pool.id])
            for pool in topology.pools
            if pool.kind is not PoolKind.VRAM
        }
        return SweepReading(available, usage, split=split, cache=cache)


def demo_components(config: DaemonConfig, _: DriverKind) -> Components:
    driver = FakeDriver(boot_id=FAKE_BOOT_ID, exit_on_stop=True, unknown_is_gone=True)
    host = DemoHost(config, driver.is_alive)
    return Components(driver, host, host, FAKE_BOOT_ID)


@dataclass(frozen=True, slots=True)
class Machine:
    """One of the machines that the demo is linked to."""

    config: DaemonConfig
    leases: tuple[tuple[str, str], ...]


def _config(data: Mapping[str, Any], directory: Path) -> DaemonConfig:
    return DaemonConfig.model_validate({**data, "state_dir": str(directory / data["state_dir"])})


def demo_machines(directory: Path) -> list[Machine]:
    data = tomllib.loads(files("ballastd").joinpath("demo_machines.toml").read_text("utf-8"))
    return [
        Machine(
            _config(found["config"], directory / f"machine-{number}"),
            tuple((workload, owner) for workload, owner in found["leases"]),
        )
        for number, found in enumerate(data["machines"], 1)
    ]


def demo_config(directory: Path) -> DaemonConfig:
    data = tomllib.loads(files("ballastd").joinpath("demo.toml").read_text("utf-8"))
    return _config(data, directory)


def demo_app(directory: Path, port: int) -> tuple[FastAPI, ServerSettings]:
    """The demo's own machine, with the others started and linked to it when it starts."""
    from ballastd.api.server import create_app  # noqa: PLC0415

    linked = importlib.util.find_spec("cryptography") is not None

    def build(config: DaemonConfig, at: Path) -> tuple[FastAPI, ServerSettings]:
        at.mkdir(parents=True, exist_ok=True)
        settings = ServerSettings(
            config=config,
            driver="fake",
            host=DEMO_HOST,
            port=port,
            read_metrics=ExampleModel().read,
            links_dir=at / "links" if linked else None,
        )
        return create_app(settings, components_factory=demo_components), settings

    app, settings = build(demo_config(directory), directory)
    machines = demo_machines(directory) if linked else []
    others = [
        (build(machine.config, directory / f"machine-{number}")[0], machine)
        for number, machine in enumerate(machines, 1)
    ]
    alone = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def together(_: FastAPI) -> AsyncIterator[None]:
        async with contextlib.AsyncExitStack() as stack:
            for other, machine in others:
                other.state.links.listen(_free_address())
                await stack.enter_async_context(other.router.lifespan_context(other))
                for workload, owner in machine.leases:
                    await other.state.runtime.orchestrator.acquire(workload, owner)
            if others:
                app.state.links.listen(_free_address())
            await stack.enter_async_context(alone(app))
            orchestrator = app.state.runtime.orchestrator
            orchestrator.store.keep_cache_use(_cache_use(orchestrator.spec(INITIAL[0][0])))
            for other, machine in others:
                await _pair(app.state.links, other.state.links, machine)
            yield

    app.router.lifespan_context = together
    return app, settings


def _free_address() -> Address:
    with socket.socket() as sock:
        sock.bind((DEMO_HOST, 0))
        return Address(host=DEMO_HOST, port=sock.getsockname()[1])


async def _pair(here: Links, there: Links, machine: Machine) -> None:
    listener = there.store.read().listener
    assert listener is not None  # noqa: S101
    invitation = there.invite(Address(host=listener.host, port=listener.port))
    identity = await here.connect(
        Address(host=invitation.host, port=invitation.port),
        invitation.fingerprint,
        machine.config.daemon.display_name or "Linked machine",
        invitation.code,
    )
    there.approve(identity, "control")
    async with asyncio.timeout(10):
        await here.share_back(invitation.fingerprint, "control")


def load_initial(url: str) -> None:
    client = BallastClient(url, timeout=30.0)
    for workload, owner in INITIAL:
        client.call("POST", "/leases", {"workload": workload, "owner": owner})
