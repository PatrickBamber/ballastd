"""The ``trial`` suite without a real model: nothing that runs on this machine is touched.

Every run is a daemon of its own in this process, with the ``fake`` driver, on a free loopback
port and with a temporary state directory. Its model is a small server that has no weights and
reports vLLM's figures. The memory of the machine is made up. The daemon, its settings, its
reading of the figures and its stops are the real code. The blocks, arms and times are those of
``trial``. As nothing real is loaded, all runs go on at the same time.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import Any, Final

import uvicorn

from ballastd.api.runtime import FAKE_BOOT_ID, Components, ServerSettings
from ballastd.api.server import create_app
from ballastd.client import ApiError, BallastClient
from ballastd.config import DaemonConfig, DriverKind
from ballastd.drivers.demo import SyntheticHost
from ballastd.drivers.fake import FakeDriver
from ballastd.lease import ProcessIdentity
from ballastd.orchestrator.attribution import AttributedHold
from ballastd.orchestrator.sweep import SweepReading
from benchmark.common import GIB, now, record_run, write_csv, write_json
from benchmark.isolated import OWNER, Row
from benchmark.trial import ARMS, GIVE_UP_S, KNOBS, MAIN, MOST_PAIRS, SEED, SPEED, plan

CAPACITY: Final = 122 * GIB
FLOOR: Final = 6 * GIB
SYSTEM: Final = 22 * GIB
CHARGE: Final = 44 * GIB
USED: Final = 41 * GIB
LOAD_S: Final = 98.0
"""The usual time of a start of the language model, from the journal of the machine in use."""
ANSWER_S: Final = 1.0
CHUNK: Final = GIB // 4
KEEP: Final = 5 * GIB
LATE_S: Final = 1.0
"""If this process is ever later than this, its times are not to be trusted."""


class Memory:
    """The made-up memory, and the other program that takes it as ``hog.py`` does."""

    def __init__(self) -> None:
        self.loaded = False
        self.other = 0
        self.wanted = 0
        self.short = 0
        self._refused = False

    @property
    def available(self) -> int:
        return CAPACITY - SYSTEM - self.other - (USED if self.loaded else 0)

    def hold(self, size: float) -> None:
        self.wanted = max(0, round(size / CHUNK)) * CHUNK

    def step(self) -> None:
        """A quarter of a second: 1 GiB/s up, at once down, never the last ``KEEP`` bytes."""
        self.other = min(self.other, self.wanted)
        if self.other == self.wanted:
            self._refused = False
        elif self.available - CHUNK < KEEP:
            self.short += not self._refused
            self._refused = True
        else:
            self.other += CHUNK
            self._refused = False


class Model:
    """What a vLLM server says of itself, without one."""

    def __init__(self) -> None:
        self.ready_at = 0.0
        self.tokens = 0
        self.running = 0
        self.port = 0

    def start(self, after_s: float) -> None:
        self.ready_at = time.monotonic() + after_s
        self.tokens = 0

    async def answer(self) -> None:
        if time.monotonic() < self.ready_at:
            raise ConnectionError("the model is still loading")
        self.running += 1
        try:
            await asyncio.sleep(ANSWER_S)
            self.tokens += 120
        finally:
            self.running -= 1

    def page(self) -> str:
        return (
            f"vllm:num_requests_running {self.running}\nvllm:num_requests_waiting 0\n"
            f"vllm:generation_tokens_total {self.tokens}\nvllm:prompt_tokens_total {self.tokens}\n"
        )

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with suppress(OSError, asyncio.IncompleteReadError):
            await reader.readuntil(b"\r\n\r\n")
            ready = time.monotonic() >= self.ready_at
            body = self.page().encode() if ready else b""
            state = b"200 OK" if ready else b"503 Service Unavailable"
            size = str(len(body)).encode()
            writer.write(b"HTTP/1.1 " + state + b"\r\nConnection: close\r\n")
            writer.write(
                b"Content-Type: text/plain\r\nContent-Length: " + size + b"\r\n\r\n" + body
            )
            await writer.drain()
        writer.close()


class Host(SyntheticHost):
    """Measures the made-up memory in place of the machine's."""

    def __init__(self, config: DaemonConfig, driver: FakeDriver, memory: Memory) -> None:
        super().__init__(config.topology)
        self._running = driver.is_alive
        self._memory = memory

    def read(
        self,
        workloads: Mapping[str, ProcessIdentity | None],
        holds: Mapping[str, AttributedHold] | None = None,
    ) -> SweepReading:
        alive = {name: p is not None and self._running(p) for name, p in workloads.items()}
        self._memory.loaded = any(alive.values())
        usage = {name: {"gpu0": USED} if there else {} for name, there in alive.items()}
        return SweepReading({"unified": self._memory.available}, usage)


class Driver(FakeDriver):
    """A start takes as long as a real one, but the first, which nobody waits for."""

    def __init__(self, model: Model) -> None:
        super().__init__(boot_id=FAKE_BOOT_ID, exit_on_stop=True, unknown_is_gone=True)
        self._model = model

    def launch(self, workload_id: str, spec: Any) -> ProcessIdentity:
        self._model.start(LOAD_S if self.launched else 0.0)
        return super().launch(workload_id, spec)


def config(directory: Path, model_port: int) -> DaemonConfig:
    server = f"http://127.0.0.1:{model_port}"
    return DaemonConfig.model_validate(
        {
            "state_dir": str(directory),
            "daemon": {"driver": "fake"},
            "topology": {
                "pools": [
                    {
                        "id": "unified",
                        "kind": "unified",
                        "capacity_bytes": CAPACITY,
                        "floor_bytes": FLOOR,
                    }
                ],
                "domains": [{"id": "gpu0", "kind": "device", "pool": "unified"}],
            },
            "workloads": [
                {
                    "name": MAIN,
                    "charges": {"gpu0": CHARGE},
                    "startup_timeout_s": GIVE_UP_S,
                    "launch": {"argv": ["/stand-in"]},
                    "readiness": {"kind": "http", "url": f"{server}/health", "interval_s": 0.5},
                    "metrics": {"kind": "vllm", "url": server},
                }
            ],
            "policies": {MAIN: {"idle_after_s": 900.0 / SPEED, "recent_within_s": 3600.0 / SPEED}},
        }
    )


class Run:
    """One arm of one block, with a daemon and a machine of its own."""

    def __init__(self, block: Row, arm: str, rows: dict[str, list[Row]]) -> None:
        self.block = block
        self.arm = arm
        self.name: Row = {"repeat": block["block"], "kind": block["kind"], "arm": arm}
        self.rows = rows
        self.memory = Memory()
        self.model = Model()
        self.begun = 0.0
        self.port = 0

    def at(self) -> float:
        return round(time.monotonic() - self.begun, 1)

    async def until(self, key: str) -> None:
        await asyncio.sleep(max(0.0, self.begun + float(str(self.block[key])) - time.monotonic()))

    async def call(self, method: str, path: str, body: Mapping[str, object] | None = None) -> Any:
        """Only ever this run's own daemon: no address or token comes from outside."""
        client = BallastClient(f"http://127.0.0.1:{self.port}", timeout=GIVE_UP_S + 60)
        return await asyncio.to_thread(client.call, method, path, body)

    async def there(self) -> bool:
        status = await self.call("GET", "/status")
        return any(w["state"] == "running" for w in status["workloads"])

    async def ready(self) -> str:
        try:
            lease = {"workload": MAIN, "owner": OWNER, "ttl_s": "never", "idle_ttl_s": "never"}
            if not await self.there():
                await self.call("POST", "/leases", lease)
            await self.model.answer()
        except ApiError as exc:
            return "refused" if exc.status == 409 else exc.code
        except ConnectionError as exc:
            return type(exc).__name__
        return ""

    async def other(self) -> None:
        await self.until("at_s")
        pool = (await self.call("GET", "/status"))["pools"][0]
        share = float(str(self.block["room_pct"])) / 100
        self.memory.hold(pool["admissible_bytes"] - share * pool["capacity_bytes"])
        await self.until("until_s")
        self.memory.hold(0)

    async def tick(self) -> None:
        while True:
            await asyncio.sleep(0.25)
            self.memory.step()

    async def sample(self) -> None:
        while True:
            await asyncio.sleep(2)
            status = await self.call("GET", "/status")
            room = status["pools"][0]["admissible_bytes"]
            self.rows["samples"].append(
                {
                    **self.name,
                    "at_s": self.at(),
                    "room_bytes": room or 0,
                    "room_known": int(room is not None),
                    "available_bytes": self.memory.available,
                    "other_gib": round(self.memory.other / GIB, 1),
                    "short": self.memory.short,
                    "model": status["workloads"][0]["state"] if status["workloads"] else "gone",
                }
            )

    async def scenario(self) -> None:
        if problem := await self.ready():
            raise RuntimeError(f"the stand-in does not start: {problem}")
        self.begun = time.monotonic()
        await self.call(
            "POST", "/optimise/settings", {name: ARMS[self.arm].get(name) for name in KNOBS}
        )
        await self.call("POST", "/optimise/auto", {"mode": "balanced"})
        helpers = [asyncio.create_task(each) for each in (self.tick(), self.sample())]
        other = asyncio.create_task(self.other())
        await self.until("again_s")
        asked, loaded = self.at(), await self.there()
        started = time.monotonic()
        error = await self.ready()
        waited = time.monotonic() - started if not error else GIVE_UP_S
        self.rows["requests"].append(
            {
                **self.name,
                "at_s": asked,
                "model": MAIN,
                "loaded": int(loaded),
                "waited_s": round(waited, 2),
                "error": error,
            }
        )
        await self.call("POST", "/optimise/auto", {"mode": "off"})
        await other
        for each in helpers:
            each.cancel()
        for result in await asyncio.gather(*helpers, return_exceptions=True):
            if not isinstance(result, asyncio.CancelledError):
                raise RuntimeError("a part of the run ended early") from result
        states = [w["state"] for w in (await self.call("GET", "/status"))["workloads"]]
        if states not in ([], ["running"]):
            raise RuntimeError(f"a release was not verified: {states}")
        for stop in (await self.call("GET", "/optimise/shadow"))["recent"]:
            if stop["arm"] == "real":
                self.rows["stops"].append(
                    {
                        **self.name,
                        "at_s": round(self.at() - stop["ago_s"], 1),
                        "model": stop["spec_name"],
                        "idle_s": round(stop["idle_s"], 1),
                        "room_bytes": stop["room_bytes"],
                        "frees_bytes": stop["frees_bytes"],
                    }
                )

    async def play(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ballastd-standin-") as folder:
            async with await asyncio.start_server(self.model.serve, "127.0.0.1", 0) as model:
                made = config(Path(folder), model.sockets[0].getsockname()[1])

                def components(found: DaemonConfig, _: DriverKind) -> Components:
                    driver = Driver(self.model)
                    host = Host(found, driver, self.memory)
                    return Components(driver, host, host, FAKE_BOOT_ID)

                app = create_app(
                    ServerSettings(config=made, driver="fake"), components_factory=components
                )
                server = uvicorn.Server(
                    uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
                )
                server.install_signal_handlers = lambda: None  # type: ignore[attr-defined]
                serving = asyncio.create_task(server._serve())
                try:
                    while not server.started:
                        if serving.done():
                            await serving
                            raise RuntimeError("the daemon of the run ended at once")
                        await asyncio.sleep(0.05)
                    self.port = server.servers[0].sockets[0].getsockname()[1]
                    await self.scenario()
                finally:
                    server.should_exit = True
                    await serving


async def lateness(found: list[float]) -> None:
    while True:
        begun = time.monotonic()
        await asyncio.sleep(0.1)
        found.append(time.monotonic() - begun - 0.1)


async def play(blocks: list[Row]) -> tuple[dict[str, list[Row]], float]:
    rows: dict[str, list[Row]] = {k: [] for k in ("requests", "stops", "samples")}
    runs = [
        Run(block, arm, rows)
        for block in blocks
        for arm in list(block["arms"])  # type: ignore[call-overload]
    ]
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(8 * len(runs)))
    late: list[float] = [0.0]
    watch = asyncio.create_task(lateness(late))
    try:
        async with asyncio.TaskGroup() as group:
            for run in runs:
                group.create_task(run.play())
    finally:
        watch.cancel()
    for kind in rows.values():
        kind.sort(
            key=lambda row: (int(str(row["repeat"])), str(row["arm"]), float(str(row["at_s"])))
        )
    return rows, max(late)


def main(out: Path, *, quick: bool) -> None:
    """``quick``: one pair and one runaway block of another seed. Not scored."""
    started, seed = now(), 1 if quick else SEED
    blocks = [each for each in plan(seed) if not quick or each["block"] in (1, MOST_PAIRS + 1)]
    write_json(out / "raw" / "standin_plan.json", blocks)
    rows, late = asyncio.run(play(blocks))
    for name, found in rows.items():
        if found:
            write_csv(out / "raw" / f"standin_{name}.csv", found)
    write_json(out / "raw" / "standin_clock.json", {"latest_s": round(late, 3)})
    if late > LATE_S:
        raise RuntimeError(f"this process was {late:.1f} s late, so the times do not count")
    record_run(out, "standin", started, seed=seed, speed=SPEED, quick=quick, load_s=LOAD_S)
