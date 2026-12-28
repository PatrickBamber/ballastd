"""Status and dry runs ask the admission guard without changing what it remembers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ballastd.api.runtime import Components, DaemonRuntime, ServerSettings, build_components
from ballastd.api.server import create_app
from ballastd.config import DaemonConfig, DriverKind
from ballastd.errors import ProbeError
from ballastd.orchestrator.host_guard import HostGuard
from ballastd.orchestrator.psi_guard import ThrashGuard
from ballastd.probes.protocol import RefaultCounters
from tests.asgi import AsgiClient, running
from tests.test_dashboard_api import parse, workload
from tests.test_headroom_api import MIB, OWNER, Refaults, guarded
from tests.test_host_guard import Programs, reading
from tests.test_host_guard_daemon import Mac

S = 10**9
STATUS = ("GET", "/status", None)
PLAN = ("POST", "/plan", {"workload": "one"})
Look = tuple[str, str, dict[str, str] | None]


class Swap:
    """The guard of macOS. Its counter is what was written to swap."""

    limit = 100 * MIB

    def __init__(self) -> None:
        self.now = 0
        self.mac = Mac()
        self.guard = HostGuard(self.mac, Programs(), clock=lambda: self.now)
        self.write(0)

    def write(self, total: int) -> None:
        self.mac.now = reading(swapped_out_bytes=total)

    def lose(self) -> None:
        self.mac.now = reading(swapped_out_bytes=None)

    def check(self) -> float | None:
        """A real check of the guard, and the rate that it reports."""
        return next(s.value for s in self.guard.check().signals if s.name == "swapouts")

    def assert_shown(self, status: dict[str, Any], rate: float) -> None:
        signals = status["pressure_guard"]["signals"]
        found = next(s for s in signals if s["name"] == "swapouts")
        assert found["value"] == pytest.approx(rate)
        assert found["state"] == ("refusing" if rate >= self.limit else "ok")


class Cache(Refaults):
    """The thrash guard. Its counter is the refaulted file pages."""

    limit = 50_000

    def __init__(self) -> None:
        super().__init__()
        self.now = 0
        self.lost = False
        self.guard = ThrashGuard(self, self, clock=lambda: self.now)

    def read_refaults(self) -> RefaultCounters:
        if self.lost:
            raise ProbeError("cannot read the counters")
        return super().read_refaults()

    def write(self, total: int) -> None:
        self.count, self.lost = total, False

    def lose(self) -> None:
        self.lost = True

    def check(self) -> float | None:
        """A real check of the guard, and the rate that it reports."""
        rates = self.guard.check().rates
        return None if rates is None else rates.file_per_s

    def assert_shown(self, status: dict[str, Any], rate: float) -> None:
        said = f"refault.file_per_s={rate:g} >= {self.limit:g}"
        assert status["psi"]["reason"] == (said if rate >= self.limit else None)


Source = Swap | Cache


@pytest.fixture(params=[Swap, Cache], ids=["host", "thrash"])
def source(request: pytest.FixtureRequest) -> Source:
    found: Source = request.param()
    return found


@pytest.fixture(autouse=True)
def no_host_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """The loop of the daemon also samples the guard of macOS. Only requests may do so here."""

    async def quiet(_: DaemonRuntime) -> bool:
        return False

    monkeypatch.setattr(DaemonRuntime, "_look_at_host", quiet)


def serve(
    tmp_path: Path, source: Source, scenario: Callable[[AsgiClient], Awaitable[None]]
) -> None:
    config = parse(tmp_path, workload("one", 4))

    def factory(found: DaemonConfig, _: DriverKind) -> Components:
        return guarded(source.guard)(replace(build_components(found, "fake")), found)

    async def body() -> None:
        settings = ServerSettings(config=config, driver="fake")
        async with running(create_app(settings, components_factory=factory)) as client:
            await scenario(client)

    asyncio.run(body())


async def admitted(c: AsgiClient) -> bool:
    made = await c.request("POST", "/reservations", {"size": "1GiB", "owner": OWNER})
    if made.status == 503:
        assert made.data["error"]["code"] == "memory_thrashing", made.data
        return False
    assert made.status in (200, 201), made.data
    return True


async def look(c: AsgiClient, what: Look, asked: bool = True) -> dict[str, Any]:
    """Ask many times, or not at all."""
    data: dict[str, Any] = {}
    for _ in range(20 if asked else 0):
        found = await c.request(*what)
        assert found.status == 200, found.data
        data = found.data
    return data


@pytest.mark.parametrize("asked", [False, True])
@pytest.mark.parametrize("what", [STATUS, PLAN], ids=["status", "plan"])
@pytest.mark.parametrize(
    ("looked", "final", "refused"),
    [(20.0, 20.0, True), (0.0, 2.0, False)],
    ids=["burst", "spike"],
)
def test_a_look_does_not_change_the_next_admission(
    tmp_path: Path,
    source: Source,
    *,
    what: Look,
    asked: bool,
    looked: float,
    final: float,
    refused: bool,
) -> None:
    async def scenario(c: AsgiClient) -> None:
        assert await admitted(c)
        source.now = 10 * S
        source.write(int(looked * source.limit))
        await look(c, what, asked)
        source.now = 11 * S
        source.write(int(final * source.limit))
        assert await admitted(c) is not refused
        assert source.check() == pytest.approx(final * source.limit / 11)

    serve(tmp_path, source, scenario)


@pytest.mark.parametrize("asked", [False, True])
@pytest.mark.parametrize(
    ("looked", "short", "refused"),
    [(8, 0, True), (0, 1, False)],
    ids=["at_the_limit", "just_below"],
)
def test_the_average_is_judged_at_the_limit(
    tmp_path: Path, source: Source, *, asked: bool, looked: int, short: int, refused: bool
) -> None:
    async def scenario(c: AsgiClient) -> None:
        assert await admitted(c)
        source.now = 5 * S
        source.write(looked * source.limit)
        await look(c, STATUS, asked)
        source.now = 10 * S
        total = 10 * source.limit - short
        source.write(total)
        assert await admitted(c) is not refused
        assert source.check() == pytest.approx(total / 10)

    serve(tmp_path, source, scenario)


@pytest.mark.parametrize(("after", "elapsed"), [(S - 1, False), (S, True)], ids=["below", "at"])
@pytest.mark.parametrize(("before", "then"), [(20, 0.5), (0, 5.0)], ids=["refusing", "clear"])
def test_the_rate_is_kept_for_the_minimum_interval(
    tmp_path: Path, source: Source, *, before: int, then: float, after: int, elapsed: bool
) -> None:
    """The counter moves between the look and the admission, which has to see that."""

    async def scenario(c: AsgiClient) -> None:
        assert await admitted(c)
        source.now = 10 * S
        source.write(before * source.limit)
        assert await admitted(c) is not bool(before)
        source.now += after
        kept = before * source.limit / 10
        source.assert_shown(await look(c, STATUS), 0 if elapsed else kept)
        source.write(int((before + then) * source.limit))
        rate = then * source.limit if elapsed else kept
        assert await admitted(c) is (rate < source.limit)
        assert source.check() == pytest.approx(rate)

    serve(tmp_path, source, scenario)


@pytest.mark.parametrize("asked", [False, True])
@pytest.mark.parametrize(
    ("before", "looked", "final", "refused"),
    [(20.0, 20.0, 23.0, True), (0.0, 1.2, 1.2, False)],
    ids=["refusing", "clear"],
)
def test_a_look_does_not_restart_the_minimum_interval(
    tmp_path: Path,
    source: Source,
    *,
    asked: bool,
    before: float,
    looked: float,
    final: float,
    refused: bool,
) -> None:
    async def scenario(c: AsgiClient) -> None:
        assert await admitted(c)
        source.now = 10 * S
        source.write(int(before * source.limit))
        assert await admitted(c) is not bool(before)
        source.now = 11 * S
        source.write(int(looked * source.limit))
        await look(c, STATUS, asked)
        source.now = 11 * S + S // 2
        source.write(int(final * source.limit))
        assert await admitted(c) is not refused
        assert source.check() == pytest.approx((final - before) * source.limit / 1.5)

    serve(tmp_path, source, scenario)


@pytest.mark.parametrize("asked", [False, True])
def test_looks_do_not_start_the_first_rate(tmp_path: Path, source: Source, asked: bool) -> None:
    async def scenario(c: AsgiClient) -> None:
        await look(c, STATUS, asked)
        await look(c, PLAN, asked)
        source.now = 10 * S
        source.write(20 * source.limit)
        await look(c, STATUS, asked)
        source.now = 20 * S
        source.write(40 * source.limit)
        assert await admitted(c)
        assert source.check() is None

    serve(tmp_path, source, scenario)


@pytest.mark.parametrize("asked", [False, True])
@pytest.mark.parametrize("failure", ["reset", "unreadable"])
def test_a_failed_look_forgets_nothing(
    tmp_path: Path, source: Source, asked: bool, failure: str
) -> None:
    async def scenario(c: AsgiClient) -> None:
        source.write(30 * source.limit)
        assert await admitted(c)
        source.now = 10 * S
        if failure == "reset":
            source.write(0)
        else:
            source.lose()
        await look(c, STATUS, asked)
        source.now = 10 * S + S // 2
        source.write(50 * source.limit)
        assert not await admitted(c)
        assert source.check() == pytest.approx(20 * source.limit / 10.5)

    serve(tmp_path, source, scenario)


def test_status_says_what_an_admission_would_be_told(tmp_path: Path, source: Source) -> None:
    async def scenario(c: AsgiClient) -> None:
        assert await admitted(c)
        for seconds, total, refused in ((10, 20, True), (20, 20, True), (40, 20, False)):
            source.now = seconds * S
            source.write(total * source.limit)
            found = await look(c, STATUS)
            assert found["psi"]["thrashing"] is refused
            source.assert_shown(found, total * source.limit / seconds)
            assert (await look(c, PLAN))["thrashing"] is refused
        assert await admitted(c)

    serve(tmp_path, source, scenario)
