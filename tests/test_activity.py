"""Live figures: host counters from a fake root, rates between samples, ``GET /activity``."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from ballastd.api import activity as activity_module
from ballastd.api import service
from ballastd.api.activity import ActivityMonitor
from ballastd.api.runtime import ServerSettings
from ballastd.api.schemas import ActivityResponse, HostActivityView, LoadedModelView
from ballastd.api.server import create_app
from ballastd.config import DaemonConfig
from ballastd.metrics import (
    MetricsSource,
    OllamaModel,
    OllamaReading,
    VllmReading,
    read_metrics,
)
from ballastd.probes.activity import HostCounters, read_host_counters
from tests.asgi import AsgiClient, running
from tests.test_api import make_config
from tests.test_metrics import reply, serving

UNKNOWN_HOST = HostActivityView()


def source(port: int = 18000, kind: str = "vllm") -> MetricsSource:
    return MetricsSource.model_validate({"kind": kind, "url": f"http://127.0.0.1:{port}"})


class World:
    def __init__(self) -> None:
        self.now = 0.0
        self.host = HostCounters(1000, 800, 0, 0)
        self.readings: dict[str, Any] = {}
        self.host_reads = 0
        self.source_reads: list[str] = []

    def read_host(self) -> HostCounters:
        self.host_reads += 1
        return self.host

    def read_source(self, found: MetricsSource, timeout_s: float) -> Any:
        assert 0 < timeout_s <= 5
        self.source_reads.append(found.url)
        return self.readings.get(found.url)

    def monitor(self) -> ActivityMonitor:
        return ActivityMonitor(self.read_host, self.read_source, lambda: self.now)


def look(monitor: ActivityMonitor, sources: Mapping[str, MetricsSource]) -> ActivityResponse:
    return asyncio.run(monitor.view(sources))


def counted(generated: float, prompt: float | None = None) -> VllmReading:
    figures = {"generation": generated} | ({} if prompt is None else {"prompt": prompt})
    counters = frozenset((f"vllm:{name}_tokens_total", "", v) for name, v in figures.items())
    return VllmReading(generated_tokens=generated, prompt_tokens=prompt, counters=counters)


def test_the_first_sample_has_no_rates() -> None:
    world, one = World(), source()
    world.host = HostCounters(1000, 800, 500, 600)
    world.readings[one.url] = VllmReading(100.0, 50.0, 2.0, 0.0, 0.25)
    view = look(world.monitor(), {"w": one})
    assert view.host == UNKNOWN_HOST
    (shown,) = view.workloads
    assert (shown.generated_tokens_per_s, shown.prompt_tokens_per_s) == (None, None)
    assert (shown.requests_running, shown.requests_waiting, shown.kv_cache_percent) == (2, 0, 25)


def test_the_second_sample_has_rates_per_second() -> None:
    world, one = World(), source()
    monitor = world.monitor()
    world.readings[one.url] = counted(100.0, 50.0)
    look(monitor, {"w": one})
    world.now = 5.0
    world.host = HostCounters(2000, 1550, 10_000, 5_000)
    world.readings[one.url] = counted(600.0, 50.0)
    view = look(monitor, {"w": one})
    assert view.host == HostActivityView(
        cpu_percent=25.0, net_received_bytes_per_s=2000.0, net_sent_bytes_per_s=1000.0
    )
    (shown,) = view.workloads
    assert (shown.generated_tokens_per_s, shown.prompt_tokens_per_s) == (100.0, 0.0)


def test_a_counter_that_started_again_has_no_rate() -> None:
    world, one = World(), source()
    monitor = world.monitor()
    world.host = HostCounters(1000, 800, 500, 500)
    world.readings[one.url] = counted(100.0, 100.0)
    look(monitor, {"w": one})
    world.now = 4.0
    world.host = HostCounters(900, 700, 100, 900)
    world.readings[one.url] = counted(4.0, 108.0)
    view = look(monitor, {"w": one})
    assert view.host == HostActivityView(net_sent_bytes_per_s=100.0)
    (shown,) = view.workloads
    assert (shown.generated_tokens_per_s, shown.prompt_tokens_per_s) == (None, None)


def test_a_total_without_its_parts_has_no_rate() -> None:
    world, one = World(), source()
    monitor = world.monitor()
    world.readings[one.url] = VllmReading(generated_tokens=1.0)
    look(monitor, {"w": one})
    world.now = 4.0
    assert look(monitor, {"w": one}).workloads[0].generated_tokens_per_s is None


@pytest.mark.parametrize("pause", [20.0, 3600.0])
def test_after_a_long_pause_there_are_no_rates(pause: float) -> None:
    world, one = World(), source()
    monitor = world.monitor()
    world.readings[one.url] = counted(1.0)
    look(monitor, {"w": one})
    world.now = pause
    world.host = HostCounters(9000, 8000, 900, 900)
    world.readings[one.url] = counted(900.0)
    view = look(monitor, {"w": one})
    assert view.host == UNKNOWN_HOST
    assert view.workloads[0].generated_tokens_per_s is None
    world.now = pause + 3
    world.readings[one.url] = counted(930.0)
    assert look(monitor, {"w": one}).workloads[0].generated_tokens_per_s == 10.0


def test_a_changed_address_gives_no_rate() -> None:
    world, old, new = World(), source(18000), source(18001)
    monitor = world.monitor()
    world.readings[old.url] = counted(1.0)
    world.readings[new.url] = counted(900.0)
    look(monitor, {"w": old})
    world.now = 3.0
    assert look(monitor, {"w": new}).workloads[0].generated_tokens_per_s is None


def test_viewers_within_two_seconds_share_one_sample() -> None:
    world, one = World(), source()
    world.readings[one.url] = VllmReading(running=1.0)
    monitor = world.monitor()

    async def both() -> tuple[ActivityResponse, ActivityResponse]:
        first, second = await asyncio.gather(monitor.view({"w": one}), monitor.view({"w": one}))
        return first, second

    first, second = asyncio.run(both())
    assert first == second
    world.now = 1.9
    assert look(monitor, {"w": one}) == first
    assert (world.host_reads, len(world.source_reads)) == (1, 1)
    world.now = 2.0
    look(monitor, {"w": one})
    assert (world.host_reads, len(world.source_reads)) == (2, 2)


def test_a_workload_that_left_is_not_shown() -> None:
    world, one, two = World(), source(18000), source(18001)
    world.readings = {one.url: VllmReading(running=1.0), two.url: VllmReading(running=2.0)}
    monitor = world.monitor()
    both = look(monitor, {"b": two, "a": one})
    assert [w.workload_id for w in both.workloads] == ["a", "b"]
    assert [w.workload_id for w in look(monitor, {"b": two}).workloads] == ["b"]
    assert look(monitor, {}).workloads == ()


def test_a_server_that_does_not_answer_is_left_out() -> None:
    world, one, two = World(), source(18000), source(18001)
    world.readings = {one.url: VllmReading()}
    view = look(world.monitor(), {"a": one, "b": two})
    assert [w.workload_id for w in view.workloads] == ["a"]


def test_loaded_models_of_ollama_are_shown() -> None:
    world, one = World(), source(kind="ollama")
    world.readings[one.url] = OllamaReading((OllamaModel("m", 10, None),))
    (shown,) = look(world.monitor(), {"w": one}).workloads
    assert shown.source == "ollama"
    assert shown.models == (LoadedModelView(name="m", bytes=10, vram_bytes=None),)
    assert shown.generated_tokens_per_s is None


def test_unreadable_host_figures_stay_unknown() -> None:
    world = World()
    world.host = HostCounters()
    monitor = world.monitor()
    look(monitor, {})
    world.now = 3.0
    assert look(monitor, {}).host == UNKNOWN_HOST
    without = ActivityMonitor(None, world.read_source, lambda: world.now)
    assert look(without, {}).host == UNKNOWN_HOST


def test_a_cpu_that_did_not_tick_has_no_percentage() -> None:
    world = World()
    monitor = world.monitor()
    look(monitor, {})
    world.now = 3.0
    assert look(monitor, {}).host.cpu_percent is None


def fake_root(root: Path, stat: str | None, dev: str | None, hardware: tuple[str, ...]) -> Path:
    (root / "proc/net").mkdir(parents=True)
    if stat is not None:
        (root / "proc/stat").write_text(stat, "ascii")
    if dev is not None:
        (root / "proc/net/dev").write_text(dev, "ascii")
    for name in hardware:
        (root / "sys/class/net" / name / "device").mkdir(parents=True)
    return root


STAT = "cpu  100 20 30 400 50 6 7 8 90 10\ncpu0 1 1 1 1 1 1 1 1 1 1\nintr 5\n"


def interface(name: str, received: int, sent: int) -> str:
    return f"{name:>6}:{received} 1 0 0 0 0 0 0 {sent} 1 0 0 0 0 0 0\n"


DEV = (
    "Inter-|   Receive                |  Transmit\n"
    " face |bytes    packets           |bytes    packets\n"
    + interface("lo", 9999, 9999)
    + interface("enp1s0", 100, 200)
    + interface("wlan0", 1000, 2000)
    + interface("docker0", 5000, 5000)
    + interface("tun0", 7000, 7000)
)


def test_counters_count_hardware_only_and_guest_time_once(tmp_path: Path) -> None:
    root = fake_root(tmp_path, STAT, DEV, ("enp1s0", "wlan0"))
    (root / "sys/class/net/docker0").mkdir()
    assert read_host_counters(root) == HostCounters(
        cpu_total=100 + 20 + 30 + 400 + 50 + 6 + 7 + 8,
        cpu_idle=450,
        net_received=1100,
        net_sent=2200,
    )


def test_missing_files_are_unknown(tmp_path: Path) -> None:
    assert read_host_counters(fake_root(tmp_path, None, None, ())) == HostCounters()


def test_only_virtual_interfaces_are_unknown_not_zero(tmp_path: Path) -> None:
    found = read_host_counters(fake_root(tmp_path, STAT, DEV, ()))
    assert (found.net_received, found.net_sent) == (None, None)
    assert found.cpu_total is not None


@pytest.mark.parametrize("stat", ["", "cpu 1 2 3\n", "intr 1 2 3 4 5 6\n", "cpu a b c d e\n"])
def test_an_unexpected_cpu_line_is_unknown(tmp_path: Path, stat: str) -> None:
    found = read_host_counters(fake_root(tmp_path, stat, None, ()))
    assert (found.cpu_total, found.cpu_idle) == (None, None)


@pytest.mark.parametrize("figures", ["1 2 3", "x 1 0 0 0 0 0 0 2"])
def test_an_unexpected_network_line_is_unknown(tmp_path: Path, figures: str) -> None:
    dev = f"a\nb\n  eth0: {figures}\n"
    found = read_host_counters(fake_root(tmp_path, STAT, dev, ("eth0",)))
    assert (found.net_received, found.net_sent) == (None, None)


def metrics_config(tmp_path: Path, url: str) -> DaemonConfig:
    config = make_config(tmp_path)
    small, *rest = config.workloads
    with_metrics = small.model_copy(
        update={"metrics": MetricsSource.model_validate({"kind": "vllm", "url": url})}
    )
    return config.model_copy(update={"workloads": (with_metrics, *rest)})


def test_the_daemon_shows_running_workloads_and_no_made_up_host_figures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]

    def monitor(**kwargs: Any) -> ActivityMonitor:
        assert kwargs == {"read_host": None, "read_source": read_metrics}
        return ActivityMonitor(read_host=None, clock=lambda: now[0])

    monkeypatch.setattr(service, "ActivityMonitor", monitor)
    requests: list[bytes] = []

    async def scenario(c: AsgiClient) -> None:
        nothing = {"cpu_percent": None, "net_received_bytes_per_s": None}
        nothing["net_sent_bytes_per_s"] = None
        first = await c.request("GET", "/activity")
        assert first.status == 200, first.data
        assert first.data == {"host": nothing, "workloads": []}
        assert requests == []

        lease = (await c.request("POST", "/leases", {"workload": "small", "owner": "me"})).data
        other = await c.request("POST", "/leases", {"workload": "pinned", "owner": "me"})
        assert other.status == 201
        now[0] += 3
        found = (await c.request("GET", "/activity")).data
        assert found["host"] == nothing
        (shown,) = found["workloads"]
        assert (shown["workload_id"], shown["requests_running"]) == (lease["workload_id"], 4.0)

        await c.request("DELETE", f"/leases/{lease['lease']['lease_id']}", {"owner": "me"})
        before = len(requests)
        assert (await c.request("GET", "/activity")).data["workloads"] == []
        now[0] += 3
        assert (await c.request("GET", "/activity")).data["workloads"] == []
        assert len(requests) == before

    with serving(reply("vllm:num_requests_running 4\n"), requests) as url:
        settings = ServerSettings(config=metrics_config(tmp_path, url), driver="fake")

        async def main() -> None:
            async with running(create_app(settings)) as client:
                await scenario(client)

        asyncio.run(main())


def test_host_counters_are_the_default_for_a_real_driver() -> None:
    assert activity_module.ActivityMonitor()._read_host is read_host_counters
