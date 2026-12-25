"""Memory figures of a DGX Spark while a large model loads, replayed through the real daemon.

The figures were read from such a host: 121.63 GiB of unified memory, a floor of 6.08 GiB,
a model charged with 68 GiB next to two smaller ones. The probes, the sweep, the engine and
the API are real; the memory is a fake ``/proc``, cgroup tree and ``nvidia-smi``.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from ballastd.api.runtime import Components, ServerSettings
from ballastd.api.server import create_app
from ballastd.config import DaemonConfig
from ballastd.drivers.fake import FakeDriver
from ballastd.ledger import ChargeLedger, ProbeSweep
from ballastd.lifecycle import WorkloadState
from ballastd.orchestrator import ProbeSweepSource
from ballastd.orchestrator.advice import (
    AdvisedPool,
    AdvisedWorkload,
    advise,
    pool_level,
)
from ballastd.topology import Topology
from tests.asgi import AsgiClient, running
from tests.test_orchestrator_harness import BOOT
from tests.test_unified_usage import SparkHost

MIB = 2**20
GIB = 2**30

CAPACITY = 124549 * MIB
"""121.63 GiB."""
FLOOR = 6226 * MIB
"""6.08 GiB."""
CHARGE = 73014444032
"""68 GiB."""
BEFORE = 109909798912
"""Headroom before the model was started."""

HOST_USED = 26030 * MIB
"""``memory.current`` (61.73 GiB) without ``inactive_file`` (36.32 GiB)."""
INACTIVE = 37192 * MIB
GPU_USED = 37110 * MIB
"""36.24 GiB."""
USED = HOST_USED + GPU_USED
"""61.66 GiB."""
EMBED = 11704 * MIB
"""11.43 GiB of an 11 GiB charge."""
RERANK = 2478 * MIB
"""2.42 GiB of a 3 GiB charge."""
RERANK_OWES = 3 * GIB - RERANK

AVAILABLE_AFTER = 42578 * MIB
"""41.58 GiB, with the model loaded."""
AVAILABLE_BEFORE = BEFORE + RERANK_OWES
OTHER_BEFORE = CAPACITY - AVAILABLE_BEFORE - EMBED - RERANK
OTHER_AFTER = CAPACITY - AVAILABLE_AFTER - EMBED - RERANK - USED


@dataclass
class Spark(SparkHost):
    other: int = OTHER_BEFORE
    """Used by everything that is no workload."""

    def free(self) -> int:
        used = sum(s.anon + s.shmem + (s.gpu or 0) for s in self.scopes.values())
        return CAPACITY - self.other - used

    def refresh(self) -> None:
        super().refresh()
        cache = sum(s.inactive for s in self.scopes.values())
        self.put(
            self.proc / "meminfo",
            f"MemTotal: {CAPACITY // 1024} kB\nMemAvailable: {self.free() // 1024} kB\n"
            f"Inactive(file): {cache // 1024} kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n",
        )


@dataclass
class Daemon:
    client: AsgiClient
    spark: Spark
    listener: socket.socket

    async def status(self) -> dict[str, Any]:
        reply = await self.client.request("GET", "/status")
        assert reply.status == 200, reply.data
        found = reply.data
        assert isinstance(found, dict)
        return found

    async def measured(self) -> dict[str, Any]:
        """``/status`` after a sweep that began after the last change."""
        first = (await self.status())["generation"]
        for _ in range(500):
            status = await self.status()
            if status["generation"] >= first + 2:
                return status
            await asyncio.sleep(0.01)
        raise AssertionError("no new sweep")

    async def pool(self) -> dict[str, Any]:
        (pool,) = (await self.measured())["pools"]
        assert pool["capacity_bytes"] == (
            pool["workload_used_bytes"]
            + pool["other_used_bytes"]
            + pool["observed_available_bytes"]
        )
        assert pool["observed_available_bytes"] == (
            pool["debt_bytes"] + pool["floor_bytes"] + pool["admissible_bytes"]
        )
        found = pool
        assert isinstance(found, dict)
        return found

    async def acquire(self, name: str) -> str:
        reply = await self.client.request("POST", "/leases", {"workload": name, "owner": "me"})
        assert reply.status == 201, reply.data
        return str(reply.data["workload_id"])

    async def start_neighbours(self) -> None:
        for name, used in (("embed", EMBED), ("rerank", RERANK)):
            wid = await self.acquire(name)
            self.spark.set(f"/ballast.slice/{wid}.scope", gpu=used)

    async def start_model(self) -> tuple[asyncio.Task[str], str]:
        """The model's lease, still waiting for readiness, and its cgroup."""
        task = asyncio.create_task(self.acquire("model"))
        for _ in range(500):
            status = await self.status()
            found = [w for w in status["workloads"] if w["spec_name"] == "model"]
            if found and found[0]["state"] == "starting":
                return task, f"/ballast.slice/{found[0]['workload_id']}.scope"
            await asyncio.sleep(0.01)
        raise AssertionError("the model did not start")

    def load(self, group: str, used: int) -> None:
        """The model has ``used`` bytes; what else runs changes a little on the way."""
        host = used * HOST_USED // USED // MIB * MIB
        self.spark.other = OTHER_BEFORE - (OTHER_BEFORE - OTHER_AFTER) * used // USED
        self.spark.set(group, anon=host, inactive=INACTIVE * used // USED, gpu=used - host)

    async def finish(self, task: asyncio.Task[str]) -> str:
        self.listener.listen()
        return await asyncio.wait_for(task, 10)


def serve(
    tmp_path: Path, scenario: Callable[[Daemon], Awaitable[None]], *, shares_pages: bool = False
) -> None:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    spark = Spark(tmp_path / "host")

    def workload(name: str, charge: int, **extra: Any) -> dict[str, Any]:
        return {
            "name": name,
            "charges": {"gpu0": charge},
            "launch": {"argv": ["/usr/bin/true"]},
            "stop_grace_s": 0.1,
            "startup_timeout_s": 60.0,
            **extra,
        }

    model = workload(
        "model",
        CHARGE,
        launch={"argv": ["/usr/bin/true", "--kv-cache-memory-bytes", "20G"]},
        readiness={
            "kind": "tcp",
            "port": listener.getsockname()[1],
            "interval_s": 0.05,
            "timeout_s": 0.2,
        },
    )
    config = DaemonConfig.model_validate(
        {
            "state_dir": str(tmp_path / "state"),
            "daemon": {"driver": "fake", "sweep_interval_s": 0.02, "reap_interval_s": 0.05},
            "topology": {
                "pools": [
                    {
                        "id": "unified",
                        "kind": "unified",
                        "capacity_bytes": CAPACITY,
                        "floor_bytes": FLOOR,
                    }
                ],
                "domains": [
                    {"id": "host", "kind": "host", "pool": "unified"},
                    {"id": "gpu0", "kind": "device", "pool": "unified"},
                ],
            },
            "workloads": [model, workload("embed", 11 * GIB), workload("rerank", 3 * GIB)],
        }
    )

    def components(found: DaemonConfig, _: str) -> Components:
        driver = FakeDriver(boot_id=BOOT, exit_on_stop=True, unknown_is_gone=True)
        sweeper = ProbeSweepSource(
            found.topology,
            spark.linux,
            spark.groups,
            cgroup_of=spark.groups.group_of_pid,
            shared_gpus=spark.shared(),
            targets=spark.groups,
            targets_share_pages=shares_pages,
        )
        return Components(driver, sweeper, spark.groups, BOOT)

    async def main() -> None:
        app = create_app(
            ServerSettings(config=config, driver="fake"), components_factory=components
        )
        async with running(app) as client:
            await scenario(Daemon(client, spark, listener))

    try:
        asyncio.run(main())
    finally:
        listener.close()


def test_the_figures_of_the_loaded_model() -> None:
    """The pure equation: 41.58 available, 6.92 still promised, 34.66 of headroom."""
    topology = Topology.unified(capacity_bytes=CAPACITY, floor_bytes=FLOOR, gpu_domains=("gpu0",))
    ledger = ChargeLedger(topology)
    ledger.apply_sweep(ProbeSweep(1, 0, {"unified": CAPACITY}))
    charges = {"model": CHARGE, "embed": 11 * GIB, "rerank": 3 * GIB}
    used = {"model": USED, "embed": EMBED, "rerank": RERANK}
    for name, charge in charges.items():
        ledger.admit(name, {"gpu0": charge})
        ledger.reserve(name)
        ledger.begin_start(name)
        ledger.transition(name, WorkloadState.RUNNING)
    sweep = {name: {"gpu0": amount} for name, amount in used.items()}
    ledger.apply_sweep(ProbeSweep(2, 10, {"unified": AVAILABLE_AFTER}, sweep))

    pool = ledger.pool_headroom("unified")
    assert pool.headroom is not None
    assert pool.admissible is not None
    assert [round(x / GIB, 2) for x in (pool.debt, pool.headroom, pool.admissible)] == [
        6.92,
        34.66,
        28.58,
    ]
    assert pool.settling == 0
    assert pool_level(pool, starting=False, complete=True) == "roomy"
    advice = advise(
        [AdvisedPool(pool, "roomy")],
        [
            AdvisedWorkload(
                workload_id=name,
                spec_name=name,
                charges={"unified": charge},
                running=True,
                peak={"unified": used[name]},
                observed_s=3600,
                fully_measured=True,
            )
            for name, charge in charges.items()
        ],
    )
    (only,) = advice
    assert (only.kind, only.workload_id, only.suggested_bytes) == ("undersized", "embed", 13 * GIB)


def test_headroom_stays_where_it_is_while_the_model_loads(tmp_path: Path) -> None:
    async def scenario(d: Daemon) -> None:
        await d.start_neighbours()
        before = await d.pool()
        assert before["headroom_bytes"] == BEFORE

        task, group = await d.start_model()
        reserved = await d.pool()
        assert reserved["headroom_bytes"] == BEFORE - CHARGE
        assert reserved["settling_bytes"] == CHARGE

        available = []
        for used in (0, 9 * GIB, 21 * GIB, 33 * GIB, 45 * GIB, 57 * GIB, USED):
            d.load(group, used)
            pool = await d.pool()
            available.append(pool["observed_available_bytes"])
            assert BEFORE - CHARGE <= pool["headroom_bytes"] <= 34.67 * GIB
            assert pool["settling_bytes"] == CHARGE - used
            assert pool["level"] in ("roomy", "low", "settling")
            status = await d.status()
            assert status["measurement_problem"] is None
            (model,) = [w for w in status["workloads"] if w["spec_name"] == "model"]
            assert model["state"] == "starting"
            assert model["starting_for_s"] >= 0
            assert model["typical_start_s"] is None
        assert available == sorted(available, reverse=True)
        assert [round(a / GIB) for a in (available[0], available[-1])] == [103, 42]

        await d.finish(task)
        pool = await d.pool()
        assert [
            round(pool[key] / GIB, 2)
            for key in (
                "observed_available_bytes",
                "debt_bytes",
                "headroom_bytes",
                "admissible_bytes",
            )
        ] == [41.58, 6.92, 34.66, 28.58]
        assert (pool["level"], pool["settling_bytes"]) == ("roomy", 0)
        assert pool["cache_bytes"] == INACTIVE
        assert round(pool["other_used_bytes"] / GIB, 2) == round(OTHER_AFTER / GIB, 2)

        status = await d.status()
        (model,) = [w for w in status["workloads"] if w["spec_name"] == "model"]
        assert model["starting_for_s"] is None
        assert model["typical_start_s"] > 0
        assert model["usage"] == {"gpu0": USED}
        assert model["outstanding_bytes"] == CHARGE - USED
        assert model["pool_peak_bytes"] == {"unified": USED}
        assert model["memory"] == {
            "gpu_bytes": GPU_USED,
            "host_bytes": HOST_USED,
            "swapped_bytes": None,
            "kv_cache_bytes": 20 * GIB,
        }
        assert "argv" not in str(status)

    serve(tmp_path, scenario)


def test_a_gpu_reading_that_fails_during_a_start_is_not_an_overcommit(tmp_path: Path) -> None:
    async def scenario(d: Daemon) -> None:
        await d.start_neighbours()
        task, group = await d.start_model()
        d.load(group, USED)
        assert (await d.pool())["level"] == "roomy"

        d.spark.gpu_fails = True
        status = await d.measured()
        (pool,) = status["pools"]
        assert status["measurement_problem"]
        assert pool["headroom_bytes"] < 0
        assert pool["level"] == "settling"
        (model,) = [w for w in status["workloads"] if w["spec_name"] == "model"]
        assert model["memory"]["gpu_bytes"] is None
        assert model["memory"]["host_bytes"] == HOST_USED
        advised = (await d.client.request("POST", "/optimise/plan")).data
        assert advised["level"] == "settling"
        assert "over" not in {a["kind"] for a in advised["advice"]}

        d.spark.gpu_fails = False
        status = await d.measured()
        assert status["measurement_problem"] is None
        assert status["pools"][0]["level"] == "roomy"
        await d.finish(task)

    serve(tmp_path, scenario)


@pytest.mark.parametrize("gpu_fails", [False, True])
def test_more_promised_than_is_free_with_nothing_starting(
    tmp_path: Path, *, gpu_fails: bool
) -> None:
    async def scenario(d: Daemon) -> None:
        await d.start_neighbours()
        task, group = await d.start_model()
        d.load(group, USED)
        await d.finish(task)
        d.spark.other = OTHER_AFTER + 38 * GIB
        d.spark.gpu_fails = gpu_fails
        d.spark.refresh()
        pool = await d.pool() if not gpu_fails else (await d.measured())["pools"][0]
        assert pool["headroom_bytes"] < 0
        assert pool["level"] == ("settling" if gpu_fails else "over")
        advised = (await d.client.request("POST", "/optimise/plan")).data
        kinds = [a["kind"] for a in advised["advice"]]
        assert ("over" in kinds) is not gpu_fails
        assert "floor" in kinds
        if not gpu_fails:
            over = advised["advice"][0]
            assert (over["kind"], over["bytes"]) == ("over", -pool["headroom_bytes"])
            assert "still promised" in over["reason"]
        assert {k["code"] for k in advised["kept"]} == {"unknown"}

    serve(tmp_path, scenario)


def test_a_start_owes_all_of_it_where_the_figure_holds_file_pages(tmp_path: Path) -> None:
    """On macOS the weights of a mapped model are in the resident size and still available."""

    async def scenario(d: Daemon) -> None:
        task, group = await d.start_model()
        d.load(group, USED)
        assert (await d.pool())["settling_bytes"] == CHARGE
        await d.finish(task)
        pool = await d.pool()
        assert (pool["settling_bytes"], pool["debt_bytes"]) == (0, CHARGE - USED)

    serve(tmp_path, scenario, shares_pages=True)


@pytest.mark.parametrize(("mapped", "measured"), [(GIB - 1, True), (GIB, False)])
def test_a_model_in_mapped_files_is_not_called_too_large(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mapped: int, *, measured: bool
) -> None:
    seen: dict[str, bool] = {}

    def spy(_: object, workloads: Iterable[AdvisedWorkload]) -> tuple[()]:
        seen.update({w.spec_name: w.fully_measured for w in workloads})
        return ()

    monkeypatch.setattr("ballastd.api.service.advise", spy)

    async def scenario(d: Daemon) -> None:
        task, group = await d.start_model()
        d.load(group, USED)
        d.spark.set(group, mapped=mapped)
        await d.finish(task)
        await d.measured()
        await d.client.request("POST", "/optimise/plan")
        assert seen == {"model": measured}

    serve(tmp_path, scenario)
